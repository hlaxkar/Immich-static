"""
immich_static.server — Event-driven webhook server for real-time Immich video processing.
"""

import base64
import json
import os
import queue
import signal
import sys
import tempfile
import threading
import time
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Dict, Optional, Tuple
from urllib.parse import parse_qs, urlparse

from immich_static.client import ImmichClient
from immich_static.core import (
    CHECKPOINT_FILENAME,
    ENV,
    LOG_FIELDS,
    SENSITIVITY_PRESETS,
    VIDEO_EXTENSIONS,
    Checkpoint,
    detect_video,
    extract_frame_at_timestamp,
    extract_one_frame,
    resolve_local_video_path,
)
from immich_static.sync import (
    pull_immich_to_checkpoint,
    reconcile_single_asset_albums,
    sync_single_asset,
)

_server_stop_event = threading.Event()
_start_time = time.time()


def resolve_asset_file_path(
    asset_info: Dict[str, Any],
    folder: Optional[Path] = None,
    remote_prefix: Optional[str] = None,
    local_prefix: Optional[str] = None,
) -> Optional[Path]:
    """
    Resolves the physical filesystem path for an Immich asset on the local machine.
    Handles Docker container path mapping and direct filesystem matching.
    """
    orig_path_str = asset_info.get("originalPath") or ""
    orig_name = asset_info.get("originalFileName") or (Path(orig_path_str).name if orig_path_str else "")

    # 1. Check mapped prefix (Docker host <-> container path translation)
    if orig_path_str and remote_prefix and local_prefix:
        norm_orig = os.path.normpath(orig_path_str)
        norm_remote = os.path.normpath(remote_prefix)
        if norm_orig.startswith(norm_remote):
            rel = os.path.relpath(norm_orig, norm_remote)
            candidate = Path(local_prefix) / rel
            if candidate.is_file():
                return candidate.resolve()

    # 2. Check direct path
    if orig_path_str:
        candidate = Path(orig_path_str)
        if candidate.is_file():
            return candidate.resolve()

    # 3. Check via resolve_local_video_path
    if folder and folder.is_dir() and orig_path_str:
        resolved = resolve_local_video_path(orig_path_str, folder)
        if resolved and resolved.is_file():
            return resolved.resolve()

    # 4. Check relative to folder (IMMICH_LIBRARY_PATH)
    if folder and folder.is_dir():
        if orig_path_str:
            candidate = folder / orig_path_str.lstrip("/")
            if candidate.is_file():
                return candidate.resolve()

            parts = Path(orig_path_str).parts
            for i in range(len(parts)):
                sub_candidate = folder / Path(*parts[i:])
                if sub_candidate.is_file():
                    return sub_candidate.resolve()

        # 5. Search under folder by filename if unique or recent
        if orig_name:
            direct_name_match = folder / orig_name
            if direct_name_match.is_file():
                return direct_name_match.resolve()

    return None


def extract_asset_info_from_payload(payload: Any) -> Tuple[Optional[str], Dict[str, Any]]:
    """
    Extracts assetId and metadata dictionary from various Immich workflow webhook payload structures.
    Supports nested workflow contexts (e.g. data.asset), direct AssetDTO, and wrapped actions.
    """
    if not isinstance(payload, dict):
        return None, {}

    # 1. Immich Workflows standard structure: data -> asset -> id
    data = payload.get("data")
    if isinstance(data, dict):
        asset = data.get("asset")
        if isinstance(asset, dict) and "id" in asset:
            return str(asset["id"]), asset
        if "id" in data and any(k in data for k in ("originalPath", "type", "originalFileName", "ownerId")):
            return str(data["id"]), data

    # 2. Wrapped directly in asset container: asset -> id
    asset = payload.get("asset")
    if isinstance(asset, dict) and "id" in asset:
        return str(asset["id"]), asset

    # 3. Direct asset DTO
    if "id" in payload and any(k in payload for k in ("originalPath", "type", "originalFileName", "ownerId")):
        return str(payload["id"]), payload

    # 4. Recursive search for candidate asset dictionary
    candidates = []
    def _search(d: Any, depth: int = 0):
        if depth > 4 or not isinstance(d, dict):
            return
        if "id" in d and isinstance(d["id"], (str, int)):
            score = 0
            if "type" in d: score += 3
            if "originalPath" in d: score += 3
            if "originalFileName" in d: score += 2
            if "ownerId" in d: score += 1
            candidates.append((score, str(d["id"]), d))
        for v in d.values():
            if isinstance(v, dict):
                _search(v, depth + 1)

    _search(payload)
    if candidates:
        candidates.sort(key=lambda x: x[0], reverse=True)
        return candidates[0][1], candidates[0][2]

    # 5. Fallback for raw ID strings
    if "assetId" in payload:
        return str(payload["assetId"]), payload
    if "id" in payload:
        return str(payload["id"]), payload

    return None, payload


def extract_webhook_event_info(payload: Any) -> Tuple[List[str], Dict[str, Any], bool]:
    """
    Extracts a list of asset IDs, metadata dictionary, and a boolean indicating if it is a tag event.
    Supports single asset events, batch asset events (ids: [...]), and Immich Workflow actions.
    """
    if not isinstance(payload, dict):
        return [], {}, False

    # Check if payload indicates tag action
    action = str(payload.get("action", "") or payload.get("event", "") or payload.get("type", "")).lower()
    is_tag_event = any(k in action for k in ("tag", "label")) or any(k in payload for k in ("tagId", "tagName", "tags", "tag"))

    asset_ids: List[str] = []
    asset_data: Dict[str, Any] = dict(payload)

    # 1. Batch IDs: ids: [...] or assetIds: [...]
    raw_ids = payload.get("ids") or payload.get("assetIds")
    if isinstance(raw_ids, list):
        asset_ids.extend(str(x) for x in raw_ids if x)
    elif payload.get("data") and isinstance(payload["data"].get("ids"), list):
        asset_ids.extend(str(x) for x in payload["data"]["ids"] if x)

    # 2. Single asset extraction if no batch list found
    if not asset_ids:
        aid, data = extract_asset_info_from_payload(payload)
        if aid:
            asset_ids.append(aid)
            asset_data = data

    return asset_ids, asset_data, is_tag_event


class WebhookServer(ThreadingHTTPServer):
    """Threading HTTP server with worker queue and configuration context."""

    def __init__(
        self,
        server_address,
        handler_class,
        client: ImmichClient,
        ckpt: Checkpoint,
        thresholds: dict,
        folder: Optional[Path],
        remote_prefix: Optional[str],
        local_prefix: Optional[str],
        secret: Optional[str],
        include_dynamic: bool = True,
        extract_frame: bool = False,
        extract_dir: Optional[Path] = None,
        dry_run: bool = False,
        **kwargs: Any,
    ):
        super().__init__(server_address, handler_class)
        self.client = client
        self.ckpt = ckpt
        self.thresholds = thresholds
        self.folder = folder
        self.remote_prefix = remote_prefix
        self.local_prefix = local_prefix
        self.secret = secret
        self.include_dynamic = include_dynamic
        self.extract_frame = extract_frame
        self.extract_dir = extract_dir
        self.dry_run = dry_run
        self.worker_queue: queue.Queue = queue.Queue()


def _log(msg: str):
    """Outputs a timestamped log line with immediate buffer flushing."""
    ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    print(f"[{ts}] {msg}", flush=True)


class WebhookRequestHandler(BaseHTTPRequestHandler):
    """HTTP request handler for Immich webhook callbacks and health status."""

    server: WebhookServer

    def log_message(self, format: str, *args: Any):
        # Override standard HTTP access log to use our custom formatter
        pass

    def _client_ip(self) -> str:
        return self.client_address[0] if self.client_address else "unknown"

    def _send_json(self, status_code: int, data: dict):
        body = json.dumps(data).encode("utf-8")
        self.send_response(status_code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type, Authorization, X-Webhook-Secret")
        self.end_headers()
        self.wfile.write(body)
        log_preview = json.dumps(data)
        if len(log_preview) > 200:
            log_preview = log_preview[:200] + "...}"
        _log(f"📤 [HTTP] {self._client_ip()} <- {status_code} Response: {log_preview}")

    def do_OPTIONS(self):
        self.send_response(204)
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type, Authorization, X-Webhook-Secret")
        self.send_header("Access-Control-Max-Age", "86400")
        self.end_headers()

    def _is_authorized(self) -> bool:
        expected_secret = self.server.secret
        if not expected_secret:
            return True

        # Check X-Webhook-Secret header
        header_secret = self.headers.get("X-Webhook-Secret") or self.headers.get("x-webhook-secret")
        if header_secret and header_secret.strip() == expected_secret.strip():
            return True

        # Check Authorization header (Bearer token)
        auth_header = self.headers.get("Authorization", "")
        if auth_header.startswith("Bearer "):
            token = auth_header[7:].strip()
            if token == expected_secret.strip():
                return True

        # Check URL query param ?secret=...
        parsed = urlparse(self.path)
        query = parse_qs(parsed.query)
        if "secret" in query and query["secret"][0] == expected_secret:
            return True

        return False

    def do_GET(self):
        parsed = urlparse(self.path)
        _log(f"🔍 [HTTP] {self._client_ip()} -> GET {self.path}")
        if parsed.path in ("/", "/health", "/status", "/api/health", "/api/status"):
            uptime = round(time.time() - _start_time, 1)
            immich_ok = False
            immich_version = None
            try:
                immich_version = self.server.client.ping()
                immich_ok = True
            except Exception as e:
                immich_version = {"error": str(e)}

            self._send_json(
                200,
                {
                    "status": "ok",
                    "service": "immich-static-server",
                    "uptime_seconds": uptime,
                    "queue_size": self.server.worker_queue.qsize(),
                    "library_mount": str(self.server.folder) if self.server.folder else None,
                    "immich_connected": immich_ok,
                    "immich_version": immich_version,
                },
            )
        else:
            self._send_json(404, {"error": "Not found"})

    def do_POST(self):
        parsed = urlparse(self.path)
        content_length = int(self.headers.get("Content-Length", 0))
        _log(f"📩 [HTTP] {self._client_ip()} -> POST {self.path} ({content_length} bytes)")

        valid_paths = (
            "/webhook", "/webhook/",
            "/webhook/pull", "/webhook/pull/",
            "/webhook/album", "/webhook/album/",
            "/webhook/detect", "/webhook/detect/",
            "/api/extract-frame", "/api/extract-frame/",
        )
        if parsed.path not in valid_paths:
            self._send_json(404, {"error": f"Endpoint not found: {parsed.path}"})
            return

        if not self._is_authorized():
            _log("⚠️  [AUTH] Unauthorized webhook request rejected (invalid secret).")
            self._send_json(401, {"error": "Unauthorized. Provide valid secret token."})
            return

        # On-demand album pull endpoint
        if parsed.path in ("/webhook/pull", "/webhook/pull/"):
            _log(f"📥 [PULL] Triggered on-demand album pull via webhook...")
            try:
                res = pull_immich_to_checkpoint(self.server.client, self.server.ckpt, dry_run=self.server.dry_run)
                self._send_json(200, res)
            except Exception as e:
                _log(f"❌ [PULL-ERROR] Failed to execute pull: {e}")
                self._send_json(500, {"status": "error", "message": str(e)})
            return

        # Parse request body
        if content_length <= 0:
            self._send_json(400, {"error": "Empty request body"})
            return

        try:
            raw_body = self.rfile.read(content_length).decode("utf-8")
            payload = json.loads(raw_body)
        except Exception as e:
            self._send_json(400, {"error": f"Malformed JSON: {e}"})
            return

        # On-demand frame extraction endpoint for browser extension and API clients
        if parsed.path in ("/api/extract-frame", "/api/extract-frame/"):
            aid = str(payload.get("asset_id") or payload.get("assetId") or payload.get("id") or "")
            if not aid:
                self._send_json(400, {"status": "error", "error": "Missing 'asset_id' in request body"})
                return

            try:
                timestamp = float(payload.get("timestamp", 0.0))
            except (ValueError, TypeError):
                timestamp = 0.0

            mode = str(payload.get("mode", "exact")).lower()
            if mode not in ("exact", "smart_sharp"):
                mode = "exact"

            try:
                window_s = float(payload.get("window_s", 0.5))
            except (ValueError, TypeError):
                window_s = 0.5

            fmt = str(payload.get("format", "jpg")).lower()
            if fmt not in ("jpg", "jpeg", "png"):
                fmt = "jpg"

            try:
                quality = int(payload.get("quality", 95))
            except (ValueError, TypeError):
                quality = 95

            upload_to_immich = bool(payload.get("upload_to_immich", False))
            target_album_id = payload.get("target_album_id") or payload.get("album_id")

            _log(f"🎬 [EXTRACT-API] Extracting frame from asset '{aid}' at {timestamp:.3f}s (mode={mode}, upload={upload_to_immich})...")

            # 1. Fetch asset metadata from Immich API
            try:
                asset_info = self.server.client.get_asset_info(aid)
            except Exception as e:
                _log(f"❌ [EXTRACT-API] Failed to get asset metadata from Immich: {e}")
                self._send_json(404, {"status": "error", "error": f"Asset '{aid}' not found or Immich error: {e}"})
                return

            if not asset_info or not isinstance(asset_info, dict):
                self._send_json(404, {"status": "error", "error": f"Asset '{aid}' not found in Immich"})
                return

            # 2. Resolve video path on local storage (or download if remote)
            video_path = resolve_asset_file_path(
                asset_info,
                self.server.folder,
                self.server.remote_prefix,
                self.server.local_prefix,
            )

            temp_download_dir = None
            if not video_path or not video_path.is_file():
                _log(f"⬇️  [EXTRACT-API] Local mount not found; downloading original video for '{aid}'...")
                temp_download_dir = tempfile.TemporaryDirectory(prefix="immich_extract_vid_")
                download_dest = Path(temp_download_dir.name) / (asset_info.get("originalFileName") or f"{aid}.mp4")
                try:
                    video_path = self.server.client.download_asset(aid, download_dest)
                except Exception as e:
                    if temp_download_dir:
                        temp_download_dir.cleanup()
                    _log(f"❌ [EXTRACT-API] Failed to download video: {e}")
                    self._send_json(500, {"status": "error", "error": f"Failed to acquire video for asset {aid}: {e}"})
                    return

            try:
                # 3. Determine output path
                extract_base_dir = self.server.extract_dir or (Path("./extracted_frames").resolve())
                extract_base_dir.mkdir(parents=True, exist_ok=True)
                orig_name = asset_info.get("originalFileName") or f"asset_{aid}"
                stem = Path(orig_name).stem
                out_filename = f"{stem}_{int(timestamp * 1000)}.{fmt}"
                out_path = extract_base_dir / out_filename

                # 4. Extract frame
                extract_res = extract_frame_at_timestamp(
                    video_path=video_path,
                    out_path=out_path,
                    timestamp_s=timestamp,
                    mode=mode,
                    window_s=window_s,
                    fmt=fmt,
                    quality=quality,
                    original_file_name=orig_name,
                    date_hint=asset_info.get("fileCreatedAt"),
                    metadata_hint=asset_info,
                )

                if extract_res.get("status") != "ok":
                    self._send_json(500, {"status": "error", "error": extract_res.get("status", "extraction failed")})
                    return

                # 5. Read image bytes and encode as base64
                with open(out_path, "rb") as f:
                    img_bytes = f.read()
                b64_str = base64.b64encode(img_bytes).decode("ascii")
                mime_type = "image/png" if fmt == "png" else "image/jpeg"
                data_uri = f"data:{mime_type};base64,{b64_str}"

                # 6. Optional auto-upload to Immich
                uploaded_dto = None
                if upload_to_immich:
                    _log(f"☁️  [EXTRACT-API] Uploading extracted frame '{out_filename}' to Immich...")
                    try:
                        uploaded_dto = self.server.client.upload_asset(
                            out_path,
                            created_at=asset_info.get("fileCreatedAt"),
                        )
                        if uploaded_dto and "id" in uploaded_dto and target_album_id:
                            self.server.client.add_assets_to_album(str(target_album_id), [uploaded_dto["id"]])
                            _log(f"📁 [EXTRACT-API] Added uploaded frame to album '{target_album_id}'.")
                    except Exception as e:
                        _log(f"⚠️  [EXTRACT-API] Immich upload failed: {e}")
                        uploaded_dto = {"error": str(e)}

                response_data = {
                    "status": "ok",
                    "asset_id": aid,
                    "original_file_name": orig_name,
                    "timestamp_s": extract_res.get("timestamp_s", timestamp),
                    "sharpness": extract_res.get("sharpness", 0.0),
                    "width": extract_res.get("width", 0),
                    "height": extract_res.get("height", 0),
                    "mode": mode,
                    "format": fmt,
                    "image_data": data_uri,
                    "output_path": str(out_path),
                    "uploaded_asset": uploaded_dto,
                }
                _log(f"✅ [EXTRACT-API] Successfully extracted frame (sharpness: {extract_res.get('sharpness')})")
                self._send_json(200, response_data)
            finally:
                if temp_download_dir:
                    try:
                        temp_download_dir.cleanup()
                    except Exception:
                        pass
            return

        asset_ids, asset_data, _ = extract_webhook_event_info(payload)
        if not asset_ids:
            _log(f"⚠️  [WEBHOOK] Received webhook with no identifiable asset ID: {payload}")
            self._send_json(400, {"error": "No asset ID found in webhook payload"})
            return

        if parsed.path in ("/webhook/album", "/webhook/album/"):
            for aid in asset_ids:
                self.server.worker_queue.put(("album", aid, asset_data))
            qsize = self.server.worker_queue.qsize()
            _log(f"📁 [QUEUE] Album reconciliation enqueued for {len(asset_ids)} asset(s) (queue depth: {qsize})")
            self._send_json(202, {
                "status": "queued",
                "action": "album_reconcile",
                "asset_ids": asset_ids,
                "queue_depth": qsize,
            })
            return

        # Video detection action
        asset_type = asset_data.get("type")
        if asset_type and str(asset_type).upper() not in ("VIDEO", "LIVE_PHOTO_VIDEO"):
            _log(f"ℹ️  [FILTER] Skipped non-video asset {asset_ids[0]} (type: {asset_type})")
            self._send_json(200, {"status": "ignored", "reason": f"Asset type is {asset_type}, not VIDEO"})
            return

        for aid in asset_ids:
            self.server.worker_queue.put(("detect", aid, asset_data))
        qsize = self.server.worker_queue.qsize()
        _log(f"📥 [QUEUE] Video detection enqueued for {len(asset_ids)} asset(s) (queue depth: {qsize})")
        self._send_json(202, {
            "status": "queued",
            "action": "detect",
            "asset_ids": asset_ids,
            "queue_depth": qsize,
        })


def _worker_loop(server: WebhookServer, worker_id: int):
    """Background consumer thread that processes video assets from the queue."""
    while not _server_stop_event.is_set():
        try:
            item = server.worker_queue.get(timeout=1.0)
        except queue.Empty:
            continue

        try:
            if isinstance(item, tuple) and len(item) == 3:
                event_type, asset_id, asset_data = item
                if event_type == "album":
                    _process_queued_album_event(server, asset_id, asset_data)
                else:
                    _process_queued_asset(server, asset_id, asset_data)
            elif isinstance(item, tuple) and len(item) == 2:
                asset_id, asset_data = item
                _process_queued_asset(server, asset_id, asset_data)
        except Exception as e:
            print(f"❌ [WORKER-{worker_id}] Error processing queue item: {e}")
        finally:
            server.worker_queue.task_done()


def _process_queued_album_event(server: WebhookServer, asset_id: str, asset_data: Dict[str, Any]):
    """Processes an album reconciliation event in real-time."""
    _log(f"📁 [ALBUM-RECONCILE] Processing album reconciliation for asset {asset_id}...")
    try:
        res = reconcile_single_asset_albums(
            client=server.client,
            ckpt=server.ckpt,
            asset_id=asset_id,
            dry_run=server.dry_run,
        )
        dec = res.get("decision")
        conflict = res.get("conflict")
        album_changes = res.get("album_changes", [])
        changes_str = ", ".join(album_changes) if album_changes else "no album changes required"
        if conflict:
            _log(f"⚠️  [ALBUM-CONFLICT] Asset {asset_id} was in multiple classification albums -> resolved to REVIEW | {changes_str}")
        elif dec:
            _log(f"✅ [ALBUM-SYNC] Asset {asset_id} decision -> {dec.upper()} | {changes_str}")
        else:
            _log(f"ℹ️  [ALBUM-SYNC] Asset {asset_id}: {res.get('reason', 'no change')}")
    except Exception as e:
        _log(f"❌ [ALBUM-ERROR] Failed to reconcile albums for asset {asset_id}: {e}")


def _process_queued_asset(server: WebhookServer, asset_id: str, asset_data: Dict[str, Any]):
    """Analyzes a single video asset and syncs classification to Immich."""
    client = server.client
    ckpt = server.ckpt
    thresholds = server.thresholds

    # 1. Fetch full metadata if necessary
    full_info = dict(asset_data)
    if not full_info.get("originalPath") or not full_info.get("type"):
        try:
            fetched = client.get_asset_info(asset_id)
            if fetched:
                full_info.update(fetched)
        except Exception as e:
            print(f"⚠️  [WEBHOOK] Failed to fetch asset info for {asset_id}: {e}")

    # Check asset type
    asset_type = (full_info.get("type") or "").upper()
    if asset_type and asset_type not in ("VIDEO", "LIVE_PHOTO_VIDEO"):
        _log(f"ℹ️  [SKIP] Asset {asset_id}: type is {asset_type} (not VIDEO)")
        return

    # Check already processed in checkpoint
    if ckpt.is_done(asset_id):
        existing = ckpt.get(asset_id) or {}
        _log(f"ℹ️  [SKIP] Asset {asset_id} already classified as '{existing.get('decision', '?')}'. Skipping.")
        return

    # 2. Resolve local filesystem path
    video_path = resolve_asset_file_path(
        full_info,
        folder=server.folder,
        remote_prefix=server.remote_prefix,
        local_prefix=server.local_prefix,
    )

    temp_downloaded_file: Optional[Path] = None

    if video_path and video_path.is_file():
        pass
    else:
        # Fallback: Download asset stream via Immich API
        orig_name = full_info.get("originalFileName") or f"{asset_id}.mp4"
        ext = Path(orig_name).suffix.lower() or ".mp4"
        if ext not in VIDEO_EXTENSIONS:
            ext = ".mp4"

        _log(f"📡 [DOWNLOAD] Local file not found on mount. Streaming asset {asset_id} via Immich API...")
        temp_dir = Path(tempfile.gettempdir()) / "immich_static_cache"
        temp_file = temp_dir / f"stream_{asset_id}{ext}"
        try:
            client.download_asset(asset_id, temp_file)
            video_path = temp_file
            temp_downloaded_file = temp_file
        except Exception as e:
            _log(f"❌ [ERROR] Failed to download asset {asset_id}: {e}")
            return

    # 3. Run detection engine
    orig_name = full_info.get("originalFileName") or video_path.name
    _log(f"🎬 [DETECT] Analyzing motion for '{orig_name}' (ID: {asset_id})...")

    try:
        row = detect_video(video_path, thresholds)
    except Exception as e:
        row = {f: "" for f in LOG_FIELDS}
        row["decision"] = f"error: {e}"

    row["asset_id"] = asset_id
    row["original_file_name"] = orig_name
    row["filename"] = str(video_path.resolve())

    # Record in checkpoint under both asset_id and filepath for seamless lookup
    ckpt.record(asset_id, row)
    ckpt.record(str(video_path.resolve()), row)

    decision = row.get("decision", "unknown")
    motion = row.get("global_motion_score", "?")
    zones = row.get("active_zone_ratio", "?")
    duration = row.get("duration_s", "?")
    _log(f"📊 [DECISION] '{orig_name}' -> {decision.upper()} | motion: {motion} | active_zones: {zones} | duration: {duration}s")

    # 4. Add to matching Immich classification album
    if decision in ("static", "review", "dynamic"):
        sync_res = sync_single_asset(
            client=client,
            asset_id=asset_id,
            decision=decision,
            sync_albums=True,
            include_dynamic=server.include_dynamic,
            dry_run=server.dry_run,
        )
        _log(f"📁 [SYNC] Immich album updated for '{orig_name}': AlbumAdded={sync_res.get('album_added')}")

    # 5. Optional sharpest frame extraction
    if server.extract_frame and decision == "static" and video_path.is_file():
        out_dir = server.extract_dir or Path("./extracted_frames")
        out_dir.mkdir(parents=True, exist_ok=True)
        stem = Path(orig_name).stem
        out_frame = out_dir / f"{stem}.jpg"
        try:
            exif_info = asset.get("exifInfo") or {}
            date_hint = exif_info.get("dateTimeOriginal") or asset.get("fileCreatedAt")
            extract_one_frame(
                video_path,
                out_frame,
                fmt="jpg",
                quality=95,
                original_file_name=orig_name,
                date_hint=date_hint,
                metadata_hint={
                    "latitude": exif_info.get("latitude"),
                    "longitude": exif_info.get("longitude"),
                    "altitude": exif_info.get("altitude"),
                    "make": exif_info.get("make"),
                    "model": exif_info.get("model"),
                },
            )
            _log(f"📸 [EXTRACT] Extracted frame: {out_frame.name}")
            if not server.dry_run:
                img_created_at = None
                try:
                    from PIL import Image
                    from immich_static.exif import parse_iso_datetime
                    with Image.open(out_frame) as im:
                        exif = im.getexif()
                        if exif:
                            dto = exif.get_ifd(0x8769).get(36867) or exif.get(306)
                            if dto:
                                _, _, dt_obj = parse_iso_datetime(str(dto))
                                if dt_obj and dt_obj.year > 1971:
                                    img_created_at = dt_obj.timestamp()
                except Exception:
                    pass
                client.upload_asset(out_frame, created_at=img_created_at)
                _log(f"⬆️  [UPLOAD] Uploaded extracted frame to Immich")
        except Exception as e:
            _log(f"⚠️  [EXTRACT] Frame extraction failed: {e}")

    # 6. Cleanup temporary download
    if temp_downloaded_file and temp_downloaded_file.exists():
        try:
            temp_downloaded_file.unlink()
        except OSError:
            pass


def _signal_handler(sig, frame):
    global _server_stop_event
    print("\n🛑 Shutting down webhook server gracefully...")
    _server_stop_event.set()


def run_serve(args: Any):
    """Starts the real-time Immich webhook server daemon."""
    global _server_stop_event
    signal.signal(signal.SIGINT, _signal_handler)
    signal.signal(signal.SIGTERM, _signal_handler)

    host = getattr(args, "host", None) or os.environ.get("WEBHOOK_HOST", "0.0.0.0")
    port = int(getattr(args, "port", None) or os.environ.get("WEBHOOK_PORT", 8080))
    secret = getattr(args, "secret", None) or os.environ.get("WEBHOOK_SECRET")

    raw_folder = getattr(args, "folder", None)
    if raw_folder in ("status", "stop", "start", "restart", "logs", "install", "uninstall"):
        print(f"⚠️  Did you mean 'immich-static service {raw_folder}'?")
        print(f"   • 'immich-static serve' runs the webhook daemon directly in the foreground.")
        print(f"   • 'immich-static service {raw_folder}' controls the background systemd service.\n")
        sys.exit(1)

    folder_str = raw_folder or os.environ.get("IMMICH_LIBRARY_PATH")
    folder = Path(folder_str).resolve() if folder_str else None

    remote_prefix = getattr(args, "remote_prefix", None) or os.environ.get("IMMICH_REMOTE_PATH_PREFIX")
    local_prefix = getattr(args, "local_prefix", None) or os.environ.get("IMMICH_LOCAL_PATH_PREFIX")

    db_path_str = getattr(args, "db_path", None) or os.environ.get("DB_PATH", "./" + CHECKPOINT_FILENAME)
    ckpt = Checkpoint(Path(db_path_str).resolve())

    sensitivity = getattr(args, "sensitivity", "medium") or "medium"
    thresholds = SENSITIVITY_PRESETS.get(sensitivity, SENSITIVITY_PRESETS["medium"])

    workers_count = min(int(getattr(args, "workers", None) or 2), ENV["max_workers"])
    include_dynamic = getattr(args, "include_dynamic", True)
    extract_frame = bool(getattr(args, "extract", False))
    extract_dir = Path(getattr(args, "extract_dir", "./extracted_frames")).resolve()
    dry_run = bool(getattr(args, "dry_run", False))

    api_url = getattr(args, "api_url", None) or os.environ.get("IMMICH_API_URL")
    api_key = getattr(args, "api_key", None) or os.environ.get("IMMICH_API_KEY")

    if not api_url or not api_key:
        print("❌ Error: Immich API URL and API Key are required for webhook mode.")
        print("   Set IMMICH_API_URL and IMMICH_API_KEY in .env or pass --api-url and --api-key")
        sys.exit(1)

    client = ImmichClient(api_url, api_key)
    try:
        ver = client.ping()
        print(f"🌐 Connected to Immich Server ({ver.get('major', '')}.{ver.get('minor', '')}.{ver.get('patch', '')})")
    except Exception as e:
        print(f"❌ Could not connect to Immich API: {e}")
        sys.exit(1)

    try:
        server = WebhookServer(
            (host, port),
            WebhookRequestHandler,
            client=client,
            ckpt=ckpt,
            thresholds=thresholds,
            folder=folder,
            remote_prefix=remote_prefix,
            local_prefix=local_prefix,
            secret=secret,
            include_dynamic=include_dynamic,
            extract_frame=extract_frame,
            extract_dir=extract_dir,
            dry_run=dry_run,
        )
    except OSError as e:
        if e.errno == 98 or "already in use" in str(e).lower():
            print(f"\n❌ Error: Port {port} is already in use by another process.")
            print(f"   • If immich-static is running as a systemd service, manage it with:")
            print(f"       immich-static service status")
            print(f"       immich-static service stop")
            print(f"   • Or specify a different port with: --port <PORT>\n")
            sys.exit(1)
        raise

    # Start background worker threads
    worker_threads = []
    for i in range(workers_count):
        t = threading.Thread(target=_worker_loop, args=(server, i + 1), daemon=True)
        t.start()
        worker_threads.append(t)

    print("\n" + "=" * 65)
    print("🚀 Immich Static Webhook Daemon running!")
    print(f"   • Detection webhook: http://{host}:{port}/webhook")
    print(f"   • On-demand pull   : http://{host}:{port}/webhook/pull")
    print(f"   • Health check     : http://{host}:{port}/health")
    print(f"   • Authentication   : {'🔒 Secret enforced' if secret else '⚠️  Public (no secret set)'}")
    print(f"   • Local mount      : {folder if folder else '📡 API stream / download fallback'}")
    if remote_prefix and local_prefix:
        print(f"   • Path remapping   : {remote_prefix} -> {local_prefix}")
    print(f"   • Sensitivity      : {sensitivity}")
    print(f"   • Worker threads   : {workers_count}")
    print(f"   • Dynamic videos   : {'Synced' if include_dynamic else 'Ignored'}")
    print("=" * 65 + "\n")
    print("Press Ctrl+C to stop.\n")

    # Run server loop with periodic interruption checks
    server.timeout = 1.0
    while not _server_stop_event.is_set():
        server.handle_request()

    print("🛑 Draining queued tasks...")
    server.worker_queue.join()
    server.server_close()
    print("👋 Webhook server stopped cleanly.")
