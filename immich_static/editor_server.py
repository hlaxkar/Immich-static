"""
immich_static.editor_server — Standalone HTTP server for the Immich Video Editor.
Runs independently from immich_static.server so FFmpeg transcoding, restarts,
and job state never interfere with the live static webhook daemon.
"""

import hashlib
import hmac
import json
import os
import re
import signal
import sys
import threading
import time
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Dict, Optional, Set
from urllib.parse import parse_qs, urlparse

from immich_static.client import ImmichClient
from immich_static.core import CHECKPOINT_FILENAME, ENV
from immich_static.editor import (
    DEFAULT_EDITOR_DB_PATH,
    DEFAULT_EDITOR_WORK_DIR,
    EditorService,
    EditorStore,
)

_editor_stop_event = threading.Event()
_editor_start_time = time.time()


def _log(msg: str):
    ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    print(f"[{ts}] {msg}", flush=True)


class EditorHTTPServer(ThreadingHTTPServer):
    """Threading HTTP server hosting the Video Editor API."""

    daemon_threads = True

    def __init__(
        self,
        server_address,
        handler_class,
        editor_service: EditorService,
        secret: Optional[str] = None,
        allowed_origins: Optional[Set[str]] = None,
    ):
        super().__init__(server_address, handler_class)
        self.editor_service = editor_service
        self.secret = secret
        self.allowed_origins = set(allowed_origins or ())

    def make_preview_token(self, job_id: str) -> Optional[str]:
        if not self.secret:
            return None
        return hmac.new(
            self.secret.strip().encode("utf-8"),
            f"preview:{job_id}".encode("utf-8"),
            hashlib.sha256,
        ).hexdigest()[:32]


class EditorRequestHandler(BaseHTTPRequestHandler):
    """HTTP handler for /api/editor/* and health endpoints."""

    server: EditorHTTPServer
    MAX_JSON_BODY_BYTES = 1_048_576  # 1 MB

    def log_message(self, format: str, *args: Any):
        pass

    def _client_ip(self) -> str:
        return self.client_address[0] if self.client_address else "unknown"

    def _send_cors_headers(self):
        origin = self.headers.get("Origin", "").strip()
        if origin and (
            origin.startswith(("chrome-extension://", "moz-extension://"))
            or origin in self.server.allowed_origins
        ):
            self.send_header("Access-Control-Allow-Origin", origin)
            self.send_header("Vary", "Origin")
        self.send_header("Access-Control-Allow-Methods", "GET, HEAD, POST, DELETE, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type, Authorization, X-Webhook-Secret")

    def _send_json(self, status_code: int, data: Any):
        body = json.dumps(data).encode("utf-8")
        self.send_response(status_code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self._send_cors_headers()
        self.end_headers()
        self.wfile.write(body)

    def _attach_preview_token(self, job: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
        if not isinstance(job, dict):
            return job
        token = self.server.make_preview_token(str(job.get("job_id") or ""))
        if token:
            enriched = dict(job)
            enriched["previewToken"] = token
            return enriched
        return job

    def _is_authorized(self, preview_job_id: Optional[str] = None) -> bool:
        expected = self.server.secret
        if not expected:
            return True
        expected_clean = expected.strip()

        header_secret = self.headers.get("X-Webhook-Secret") or self.headers.get("x-webhook-secret")
        if header_secret and hmac.compare_digest(header_secret.strip(), expected_clean):
            return True

        auth_header = self.headers.get("Authorization", "")
        if auth_header.startswith("Bearer "):
            if hmac.compare_digest(auth_header[7:].strip(), expected_clean):
                return True

        parsed = urlparse(self.path)
        query = parse_qs(parsed.query)
        if preview_job_id and "token" in query:
            expected_tok = self.server.make_preview_token(preview_job_id)
            if expected_tok and hmac.compare_digest(query["token"][0].strip(), expected_tok):
                return True

        return False

    def _read_json_body(self) -> Dict[str, Any]:
        raw_len = self.headers.get("Content-Length", "0")
        try:
            content_length = int(raw_len)
        except (TypeError, ValueError):
            raise json.JSONDecodeError("Invalid Content-Length header.", str(raw_len), 0)
        if content_length < 0:
            raise json.JSONDecodeError("Negative Content-Length header.", str(raw_len), 0)
        if content_length == 0:
            return {}
        if content_length > self.MAX_JSON_BODY_BYTES:
            raise ValueError(f"Request body exceeds {self.MAX_JSON_BODY_BYTES} bytes limit.")
        raw = self.rfile.read(content_length).decode("utf-8", errors="strict")
        data = json.loads(raw) if raw.strip() else {}
        if not isinstance(data, dict):
            raise json.JSONDecodeError("JSON body must be an object.", raw, 0)
        return data

    def do_OPTIONS(self):
        self.send_response(204)
        self._send_cors_headers()
        self.send_header("Access-Control-Max-Age", "86400")
        self.end_headers()

    def do_HEAD(self):
        parsed = urlparse(self.path)
        path = parsed.path.rstrip("/") or "/"
        m_preview = re.fullmatch(r"/api/editor/jobs/([a-zA-Z0-9-]+)/preview", path)
        if m_preview:
            job_id = m_preview.group(1)
            if not self._is_authorized(preview_job_id=job_id):
                self.send_response(401)
                self._send_cors_headers()
                self.end_headers()
                return
            job = self.server.editor_service.store.get_job(job_id)
            if not job:
                self.send_response(404)
                self._send_cors_headers()
                self.end_headers()
                return
            out_path = Path(job.get("output_path") or "")
            if not out_path.is_file():
                self.send_response(410 if job.get("status") == "completed" else 409)
                self._send_cors_headers()
                self.end_headers()
                return
            self._stream_video_file(out_path, head_only=True)
            return

        if path in ("/", "/health", "/status", "/api/health", "/api/status", "/api/editor/health"):
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self._send_cors_headers()
            self.end_headers()
            return

        self.send_response(404)
        self._send_cors_headers()
        self.end_headers()

    def do_GET(self):
        parsed = urlparse(self.path)
        path = parsed.path.rstrip("/") or "/"

        if path in ("/", "/health", "/status", "/api/health", "/api/status", "/api/editor/health"):
            uptime = round(time.time() - _editor_start_time, 1)
            immich_ok = False
            immich_version: Any = None
            try:
                immich_version = self.server.editor_service.client.ping()
                immich_ok = True
            except Exception as e:
                immich_version = {"error": str(e)}

            self._send_json(200, {
                "status": "ok",
                "service": "immich-video-editor",
                "uptime_seconds": uptime,
                "queue_size": self.server.editor_service.job_queue.qsize(),
                "library_mount": str(self.server.editor_service.folder) if self.server.editor_service.folder else None,
                "immich_connected": immich_ok,
                "immich_version": immich_version,
            })
            return

        # GET /api/editor/jobs/{jobId}/preview (supports job-scoped ?token= in addition to headers)
        m_preview = re.fullmatch(r"/api/editor/jobs/([a-zA-Z0-9-]+)/preview", path)
        if m_preview:
            job_id = m_preview.group(1)
            if not self._is_authorized(preview_job_id=job_id):
                self._send_json(401, {"error": "Unauthorized. Provide valid secret or preview token."})
                return
            job = self.server.editor_service.store.get_job(job_id)
            if not job:
                self._send_json(404, {"error": f"Job '{job_id}' not found"})
                return
            out_path = Path(job.get("output_path") or "")
            if not out_path.is_file():
                if job.get("status") == "completed":
                    self._send_json(410, {"error": "Processed preview was cleaned up after commit completion."})
                else:
                    self._send_json(409, {"error": "Processed video preview is not ready yet."})
                return
            self._stream_video_file(out_path)
            return

        if not self._is_authorized():
            self._send_json(401, {"error": "Unauthorized. Provide valid secret token."})
            return

        # GET /api/editor/assets/{id}
        m_asset = re.fullmatch(r"/api/editor/assets/([a-zA-Z0-9-]+)", path)
        if m_asset:
            asset_id = m_asset.group(1)
            _log(f"🎬 [PROBE] {self._client_ip()} -> asset {asset_id}")
            try:
                info = self.server.editor_service.probe_asset(asset_id)
                self._send_json(200, info)
            except PermissionError as e:
                self._send_json(403, {"error": str(e)})
            except ValueError as e:
                self._send_json(400, {"error": str(e)})
            except Exception as e:
                status = 404 if "not found" in str(e).lower() else 500
                self._send_json(status, {"error": str(e)})
            return

        # GET /api/editor/jobs
        if path == "/api/editor/jobs":
            jobs = [self._attach_preview_token(j) for j in self.server.editor_service.store.list_jobs()]
            self._send_json(200, {"jobs": jobs})
            return

        # GET /api/editor/jobs/{jobId}
        m_job = re.fullmatch(r"/api/editor/jobs/([a-zA-Z0-9-]+)", path)
        if m_job:
            job_id = m_job.group(1)
            job = self.server.editor_service.store.get_job(job_id)
            if not job:
                self._send_json(404, {"error": f"Job '{job_id}' not found"})
                return
            self._send_json(200, self._attach_preview_token(job))
            return

        self._send_json(404, {"error": f"Endpoint not found: {parsed.path}"})

    def do_POST(self):
        parsed = urlparse(self.path)
        path = parsed.path.rstrip("/") or "/"

        if not self._is_authorized():
            self._send_json(401, {"error": "Unauthorized. Provide valid secret token."})
            return

        # POST /api/editor/jobs
        if path == "/api/editor/jobs":
            try:
                payload = self._read_json_body()
                asset_id = str(payload.get("assetId") or payload.get("asset_id") or "").strip()
                if not asset_id:
                    self._send_json(400, {"error": "Missing 'assetId' in request body."})
                    return
                operations = payload.get("operations") or {}
                output_opts = payload.get("output") or {}

                _log(f"✂️  [JOB] Submitting edit job for asset {asset_id}")
                job = self.server.editor_service.submit_job(
                    asset_id=asset_id,
                    operations=operations,
                    output=output_opts,
                    enqueue=True,
                )
                enriched = self._attach_preview_token(job)
                self._send_json(202, {
                    "jobId": job["job_id"],
                    "status": job["status"],
                    "job": enriched,
                })
            except PermissionError as e:
                self._send_json(403, {"error": str(e)})
            except (json.JSONDecodeError, ValueError) as e:
                self._send_json(400, {"error": str(e)})
            except Exception as e:
                self._send_json(500, {"error": str(e)})
            return

        # POST /api/editor/jobs/{jobId}/cancel
        m_cancel = re.fullmatch(r"/api/editor/jobs/([a-zA-Z0-9-]+)/cancel", path)
        if m_cancel:
            job_id = m_cancel.group(1)
            try:
                job = self.server.editor_service.cancel_job(job_id)
                self._send_json(200, self._attach_preview_token(job))
            except KeyError as e:
                self._send_json(404, {"error": str(e)})
            except Exception as e:
                self._send_json(500, {"error": str(e)})
            return

        # POST /api/editor/jobs/{jobId}/commit
        m_commit = re.fullmatch(r"/api/editor/jobs/([a-zA-Z0-9-]+)/commit", path)
        if m_commit:
            job_id = m_commit.group(1)
            try:
                payload = self._read_json_body()
                trash_orig = payload.get("trashOriginal")
                is_async = bool(payload.get("async", False))
                _log(f"☁️  [COMMIT] Committing replacement for job {job_id} (async={is_async})")
                if is_async:
                    job = self.server.editor_service.enqueue_commit(job_id, trash_original=trash_orig)
                    self._send_json(202, {
                        "jobId": job["job_id"],
                        "status": job["status"],
                        "job": self._attach_preview_token(job),
                    })
                else:
                    res = self.server.editor_service.commit_job(job_id, trash_original=trash_orig)
                    self._send_json(200, res)
            except PermissionError as e:
                self._send_json(403, {"error": str(e)})
            except json.JSONDecodeError as e:
                self._send_json(400, {"error": f"Invalid JSON body: {e}"})
            except KeyError as e:
                self._send_json(404, {"error": str(e)})
            except ValueError as e:
                self._send_json(409, {"error": str(e)})
            except Exception as e:
                self._send_json(500, {"error": str(e)})
            return

        self._send_json(404, {"error": f"Endpoint not found: {parsed.path}"})

    def do_DELETE(self):
        parsed = urlparse(self.path)
        path = parsed.path.rstrip("/") or "/"

        if not self._is_authorized():
            self._send_json(401, {"error": "Unauthorized. Provide valid secret token."})
            return

        m_job = re.fullmatch(r"/api/editor/jobs/([a-zA-Z0-9-]+)", path)
        if m_job:
            job_id = m_job.group(1)
            deleted = self.server.editor_service.delete_job(job_id)
            if not deleted:
                self._send_json(404, {"error": f"Job '{job_id}' not found"})
                return
            self._send_json(200, {"status": "deleted", "jobId": job_id})
            return

        self._send_json(404, {"error": f"Endpoint not found: {parsed.path}"})

    def _stream_video_file(self, file_path: Path, head_only: bool = False):
        file_size = file_path.stat().st_size
        if file_size <= 0:
            self.send_response(200)
            self.send_header("Content-Type", "video/mp4")
            self.send_header("Accept-Ranges", "bytes")
            self.send_header("Content-Length", "0")
            self._send_cors_headers()
            self.end_headers()
            return

        range_header = self.headers.get("Range")
        start = 0
        end = file_size - 1
        status = 200

        if range_header:
            m = re.fullmatch(r"bytes=(\d*)-(\d*)", range_header.strip())
            if m and (m.group(1) or m.group(2)):
                if m.group(1):
                    start = int(m.group(1))
                    end = min(int(m.group(2)), file_size - 1) if m.group(2) else (file_size - 1)
                else:
                    # Suffix byte range: bytes=-N (last N bytes)
                    suffix_len = int(m.group(2))
                    if suffix_len <= 0:
                        self.send_response(416)
                        self.send_header("Content-Range", f"bytes */{file_size}")
                        self._send_cors_headers()
                        self.end_headers()
                        return
                    start = max(0, file_size - suffix_len)
                    end = file_size - 1

                if start >= file_size or start > end:
                    self.send_response(416)
                    self.send_header("Content-Range", f"bytes */{file_size}")
                    self._send_cors_headers()
                    self.end_headers()
                    return
                status = 206

        length = end - start + 1
        self.send_response(status)
        self.send_header("Content-Type", "video/mp4")
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Content-Length", str(length))
        if status == 206:
            self.send_header("Content-Range", f"bytes {start}-{end}/{file_size}")
        self._send_cors_headers()
        self.end_headers()

        if head_only:
            return

        try:
            with open(file_path, "rb") as f:
                f.seek(start)
                remaining = length
                while remaining > 0:
                    chunk = f.read(min(256 * 1024, remaining))
                    if not chunk:
                        break
                    self.wfile.write(chunk)
                    remaining -= len(chunk)
        except (BrokenPipeError, ConnectionResetError):
            pass


def _signal_handler(sig, frame):
    global _editor_stop_event
    print("\n🛑 Shutting down Immich Video Editor server gracefully...")
    _editor_stop_event.set()


def run_editor_serve(args: Any):
    """Starts the standalone Immich Video Editor HTTP server."""
    global _editor_stop_event
    _editor_stop_event.clear()
    signal.signal(signal.SIGINT, _signal_handler)
    signal.signal(signal.SIGTERM, _signal_handler)

    host = getattr(args, "host", None) or os.environ.get("EDITOR_HOST", "0.0.0.0")
    port = int(getattr(args, "port", None) or os.environ.get("EDITOR_PORT", 9002))
    secret = getattr(args, "secret", None) or os.environ.get("EDITOR_SECRET") or os.environ.get("WEBHOOK_SECRET")

    folder_str = getattr(args, "folder", None) or os.environ.get("IMMICH_LIBRARY_PATH")
    folder = Path(folder_str).resolve() if folder_str else None
    remote_prefix = getattr(args, "remote_prefix", None) or os.environ.get("IMMICH_REMOTE_PATH_PREFIX")
    local_prefix = getattr(args, "local_prefix", None) or os.environ.get("IMMICH_LOCAL_PATH_PREFIX")

    db_path_str = getattr(args, "editor_db", None) or os.environ.get("EDITOR_DB_PATH", DEFAULT_EDITOR_DB_PATH)
    work_dir_str = getattr(args, "work_dir", None) or os.environ.get("EDITOR_WORK_DIR", DEFAULT_EDITOR_WORK_DIR)
    ckpt_db_str = os.environ.get("DB_PATH", "./" + CHECKPOINT_FILENAME)

    ffmpeg_threads = int(getattr(args, "threads", None) or os.environ.get("EDITOR_FFMPEG_THREADS", 4))
    max_upload_gb = float(os.environ.get("EDITOR_MAX_UPLOAD_GB", 10.0))
    default_quality = os.environ.get("EDITOR_DEFAULT_QUALITY", "balanced")
    trash_original = os.environ.get("EDITOR_TRASH_ORIGINAL", "true").lower() not in ("0", "false", "no")
    job_ttl_hours = float(os.environ.get("EDITOR_JOB_TTL_HOURS", 2.0))
    allow_any_owner = os.environ.get("EDITOR_ALLOW_ANY_OWNER", "false").lower() in ("1", "true", "yes")
    allowed_owner_id = os.environ.get("EDITOR_ALLOWED_OWNER_ID") or None
    cors_origins = {
        o.strip() for o in os.environ.get("EDITOR_CORS_ORIGINS", "").split(",") if o.strip()
    }

    api_url = getattr(args, "api_url", None) or os.environ.get("IMMICH_API_URL")
    api_key = getattr(args, "api_key", None) or os.environ.get("EDITOR_IMMICH_API_KEY") or os.environ.get("IMMICH_API_KEY")

    if not api_url or not api_key:
        print("❌ Error: IMMICH_API_URL and IMMICH_API_KEY (or EDITOR_IMMICH_API_KEY) are required.")
        sys.exit(1)

    client = ImmichClient(api_url, api_key)
    try:
        ver = client.ping()
        print(f"🌐 Connected to Immich Server ({ver.get('major', '')}.{ver.get('minor', '')}.{ver.get('patch', '')})")
    except Exception as e:
        print(f"❌ Could not connect to Immich API: {e}")
        sys.exit(1)

    if not allow_any_owner and not allowed_owner_id:
        try:
            me = client.get_current_user()
            if isinstance(me, dict) and me.get("id"):
                allowed_owner_id = str(me["id"])
        except Exception:
            pass

    store = EditorStore(Path(db_path_str))
    editor_service = EditorService(
        client=client,
        store=store,
        work_dir=Path(work_dir_str),
        folder=folder,
        remote_prefix=remote_prefix,
        local_prefix=local_prefix,
        ffmpeg_threads=ffmpeg_threads,
        max_upload_gb=max_upload_gb,
        default_quality=default_quality,
        trash_original=trash_original,
        checkpoint_db_path=Path(ckpt_db_str),
        allowed_owner_id=allowed_owner_id,
        job_ttl_hours=job_ttl_hours,
    )
    editor_service.start_worker()

    try:
        server = EditorHTTPServer(
            (host, port),
            EditorRequestHandler,
            editor_service=editor_service,
            secret=secret,
            allowed_origins=cors_origins,
        )
    except OSError as e:
        editor_service.stop_worker()
        if e.errno == 98 or "already in use" in str(e).lower():
            print(f"❌ Error: Port {port} is already in use. Specify another port with --port <PORT>.")
            sys.exit(1)
        raise

    print("\n" + "=" * 65)
    print("✂️  Immich Video Editor Server running (isolated from static daemon)!")
    print(f"   • Editor API     : http://{host}:{port}/api/editor/")
    print(f"   • Health check   : http://{host}:{port}/health")
    print(f"   • Authentication : {'🔒 Secret enforced' if secret else '⚠️  Public (no secret set)'}")
    print(f"   • Owner scope    : {allowed_owner_id if allowed_owner_id else 'Any owner (EDITOR_ALLOW_ANY_OWNER)'}")
    print(f"   • Local mount    : {folder if folder else '📡 API download fallback'}")
    print(f"   • Editor DB      : {Path(db_path_str).resolve()}")
    print(f"   • FFmpeg threads : {ffmpeg_threads} (max cores: {ENV['cpu_count']})")
    print("=" * 65 + "\n")

    server.timeout = 1.0
    while not _editor_stop_event.is_set():
        server.handle_request()

    editor_service.stop_worker()
    server.server_close()
    print("👋 Video Editor server stopped cleanly.")


def run_cli_edit(args: Any):
    """Headless CLI command (`immich-static edit`) for testing & scripted edits."""
    api_url = getattr(args, "api_url", None) or os.environ.get("IMMICH_API_URL")
    api_key = getattr(args, "api_key", None) or os.environ.get("EDITOR_IMMICH_API_KEY") or os.environ.get("IMMICH_API_KEY")
    if not api_url or not api_key:
        print("❌ Error: IMMICH_API_URL and IMMICH_API_KEY are required.")
        sys.exit(1)

    folder_str = getattr(args, "folder", None) or os.environ.get("IMMICH_LIBRARY_PATH")
    folder = Path(folder_str).resolve() if folder_str else None
    remote_prefix = getattr(args, "remote_prefix", None) or os.environ.get("IMMICH_REMOTE_PATH_PREFIX")
    local_prefix = getattr(args, "local_prefix", None) or os.environ.get("IMMICH_LOCAL_PATH_PREFIX")
    db_path = Path(getattr(args, "editor_db", None) or os.environ.get("EDITOR_DB_PATH", DEFAULT_EDITOR_DB_PATH))
    work_dir = Path(getattr(args, "work_dir", None) or os.environ.get("EDITOR_WORK_DIR", DEFAULT_EDITOR_WORK_DIR))

    client = ImmichClient(api_url, api_key)
    store = EditorStore(db_path)
    service = EditorService(
        client=client,
        store=store,
        work_dir=work_dir,
        folder=folder,
        remote_prefix=remote_prefix,
        local_prefix=local_prefix,
        ffmpeg_threads=int(getattr(args, "threads", 4) or 4),
    )

    operations: Dict[str, Any] = {
        "rotation": int(getattr(args, "rotate", 0) or 0),
        "removeAudio": bool(getattr(args, "remove_audio", False)),
    }
    if args.start is not None or args.end is not None:
        operations["trim"] = {
            "start": float(args.start if args.start is not None else 0.0),
            "end": float(args.end if args.end is not None else 999999.0),
        }
    if args.crop:
        parts = [int(x.strip()) for x in args.crop.split(",")]
        if len(parts) != 4:
            print("❌ --crop must be 'x,y,width,height'")
            sys.exit(1)
        operations["crop"] = {"x": parts[0], "y": parts[1], "width": parts[2], "height": parts[3]}

    job = service.submit_job(
        asset_id=args.asset_id,
        operations=operations,
        output={
            "format": "mp4",
            "quality": args.quality,
            "lossless": not bool(getattr(args, "reencode", False)),
        },
        enqueue=False,
    )
    print(f"🎬 Job {job['job_id']} created for asset {args.asset_id}. Processing...")
    done_job = service.process_job(job["job_id"])
    print(f"✅ Processed output: {done_job['output_path']} ({done_job['result']})")

    if getattr(args, "commit", False):
        print("☁️  Committing replacement to Immich (preserving albums, tags, timestamps, metadata)...")
        res = service.commit_job(job["job_id"], trash_original=not getattr(args, "keep_original", False))
        print(json.dumps(res, indent=2))
    else:
        print("ℹ️  Dry run (not uploaded). Re-run with --commit to upload & replace in Immich.")
