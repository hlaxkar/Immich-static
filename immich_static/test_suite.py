"""
immich_static.test_suite — Automated synthetic test suite for verifying immich-static components.
"""

import shutil
import subprocess
from pathlib import Path
from typing import Any

from immich_static.core import (
    SENSITIVITY_PRESETS,
    Checkpoint,
    detect_video,
    extract_one_frame,
    get_video_metadata,
)

TEST_DIR = Path("./tmp_test_env").resolve()


def generate_synthetic_videos():
    """Generates synthetic test videos using ffmpeg."""
    TEST_DIR.mkdir(parents=True, exist_ok=True)

    static_mp4 = TEST_DIR / "test_static.mp4"
    dynamic_mp4 = TEST_DIR / "test_dynamic.mp4"

    # 1. Generate Static Video (representative 9:16 vertical slide with audio track for 10 seconds)
    print("🎬 Generating synthetic static video...")
    cmd_static = [
        "ffmpeg", "-y",
        "-f", "lavfi",
        "-i", "color=c=navy:s=360x640:d=10:r=25",
        "-f", "lavfi",
        "-i", "anullsrc=r=44100:cl=stereo",
        "-vf", "drawtext=text='STATIC SLIDE':fontcolor=white:fontsize=32:x=(w-text_w)/2:y=(h-text_h)/2",
        "-c:v", "libx264",
        "-c:a", "aac",
        "-shortest",
        "-pix_fmt", "yuv420p",
        str(static_mp4)
    ]
    subprocess.run(cmd_static, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    # 2. Generate High-Motion Dynamic Video (active motion with moving elements and changing patterns)
    print("🎬 Generating synthetic dynamic video...")
    cmd_dynamic = [
        "ffmpeg", "-y",
        "-f", "lavfi",
        "-i", "testsrc2=size=640x360:rate=25:duration=5",
        "-pix_fmt", "yuv420p",
        str(dynamic_mp4)
    ]
    subprocess.run(cmd_dynamic, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    return static_mp4, dynamic_mp4


def run_tests():
    """Runs all end-to-end verification tests."""
    print("========================================")
    print("🧪 Running Immich-Static Test Suite")
    print("========================================")

    static_vid, dynamic_vid = generate_synthetic_videos()
    thresholds = SENSITIVITY_PRESETS["medium"]

    try:
        # Test 1: Metadata Extraction
        print("\n--- Test 1: Video Metadata Probe ---")
        meta_static = get_video_metadata(static_vid)
        print(f"Static video: {meta_static['width']}x{meta_static['height']}, {meta_static['duration']}s, {meta_static['fps']}fps")
        assert meta_static["width"] == 360
        assert meta_static["height"] == 640
        assert abs(meta_static["duration"] - 10.0) < 0.5
        print("✅ Metadata probe passed!")

        # Test 2: Detection on Static Video
        print("\n--- Test 2: Static Video Detection ---")
        res_static = detect_video(static_vid, thresholds)
        print(f"Static video result: decision={res_static['decision']}, motion={res_static['global_motion_score']}, zones={res_static['active_zone_ratio']}")
        assert res_static["decision"] == "static", f"Expected 'static', got {res_static['decision']}"
        print("✅ Static video correctly identified!")

        # Test 3: Detection on Dynamic Video
        print("\n--- Test 3: Dynamic Video Detection ---")
        res_dynamic = detect_video(dynamic_vid, thresholds)
        print(f"Dynamic video result: decision={res_dynamic['decision']}, motion={res_dynamic['global_motion_score']}, zones={res_dynamic['active_zone_ratio']}")
        assert res_dynamic["decision"] == "dynamic", f"Expected 'dynamic', got {res_dynamic['decision']}"
        print("✅ Dynamic video correctly identified!")

        # Test 4: SQLite Checkpointing
        print("\n--- Test 4: SQLite Resumable Checkpoint ---")
        db_file = TEST_DIR / "test_ckpt.sqlite"
        ckpt = Checkpoint(db_file)
        ckpt.clear()
        ckpt.record(str(static_vid), res_static)
        ckpt.record(str(dynamic_vid), res_dynamic)

        assert ckpt.is_done(str(static_vid)) is True
        assert ckpt.is_done(str(dynamic_vid)) is True
        assert len(ckpt.all_rows()) == 2
        print("✅ Checkpoint persistence verified!")

        # Test 5: Laplacian Frame Extraction
        print("\n--- Test 5: Laplacian Sharpness Frame Extraction ---")
        out_frame = TEST_DIR / "extracted_static.jpg"
        extract_res = extract_one_frame(static_vid, out_frame, fmt="jpg", quality=95)
        print(f"Extraction result: status={extract_res['status']}, sharpness={extract_res.get('sharpness', '?')}, timestamp={extract_res.get('timestamp_s', '?')}s")
        assert extract_res["status"] == "ok"
        assert out_frame.exists() and out_frame.stat().st_size > 0
        print("✅ Best frame extracted successfully!")

        # Test 6: Real-time Webhook Server & Async Dispatch
        print("\n--- Test 6: Real-time Webhook Server & Async Dispatch ---")
        import json
        import threading
        import time
        import urllib.request
        from immich_static.server import WebhookRequestHandler, WebhookServer, _worker_loop

        class MockImmichClient:
            def __init__(self):
                self.tagged = []
                self.album_added = []
            def ping(self):
                return {"major": 3, "minor": 2, "patch": 0}
            def get_asset_info(self, aid):
                return {
                    "id": aid,
                    "type": "VIDEO",
                    "originalPath": str(static_vid),
                    "originalFileName": static_vid.name,
                }
            def get_tags(self):
                return [{"id": "tag-static-id", "name": "video:static"}]
            def create_tag(self, name):
                return {"id": f"tag-{name}", "name": name}
            def tag_assets(self, tid, aids):
                self.tagged.extend(aids)
            def get_albums(self):
                return [{"id": "album-static-id", "albumName": "[Static] Videos"}]
            def create_album(self, name):
                return {"id": f"album-{name}", "albumName": name}
            def add_assets_to_album(self, aid, aids):
                self.album_added.extend(aids)
                return len(aids), aids
            def find_parent_motion_photo(self, vid, orig_name=None):
                return None
            def upload_asset(self, file_path, created_at=None):
                return {"id": "uploaded-asset-uuid-789", "originalFileName": Path(file_path).name}

        mock_client = MockImmichClient()
        server = WebhookServer(
            ("127.0.0.1", 0),
            WebhookRequestHandler,
            client=mock_client,
            ckpt=ckpt,
            thresholds=thresholds,
            folder=TEST_DIR,
            remote_prefix=None,
            local_prefix=None,
            secret="test_secret_123",
            include_dynamic=True,
            extract_frame=False,
            dry_run=False,
        )
        port = server.server_address[1]
        server_thread = threading.Thread(target=server.serve_forever, daemon=True)
        server_thread.start()
        worker_thread = threading.Thread(target=_worker_loop, args=(server, 1), daemon=True)
        worker_thread.start()

        # 6a: Health check
        req_health = urllib.request.Request(f"http://127.0.0.1:{port}/health")
        with urllib.request.urlopen(req_health, timeout=5) as resp:
            data = json.loads(resp.read().decode())
            assert data["status"] == "ok"
            print("   • Health check endpoint: OK (200)")

        # 6b: Auth rejection without secret
        req_no_auth = urllib.request.Request(
            f"http://127.0.0.1:{port}/webhook",
            data=json.dumps({"id": "test-1"}).encode(),
            headers={"Content-Type": "application/json"},
            method="POST"
        )
        try:
            urllib.request.urlopen(req_no_auth, timeout=5)
            assert False, "Expected HTTP 401 Unauthorized"
        except urllib.error.HTTPError as e:
            assert e.code == 401
            print("   • Auth rejection without secret: OK (401)")

        # 6c: Ignored non-video payload
        req_image = urllib.request.Request(
            f"http://127.0.0.1:{port}/webhook",
            data=json.dumps({"id": "img-1", "type": "IMAGE"}).encode(),
            headers={"Content-Type": "application/json", "X-Webhook-Secret": "test_secret_123"},
            method="POST"
        )
        with urllib.request.urlopen(req_image, timeout=5) as resp:
            data = json.loads(resp.read().decode())
            assert data["status"] == "ignored"
            print("   • Non-video filter: OK (ignored)")

        # 6d: Enqueue and process video asset
        test_asset_id = "test-video-asset-uuid-123"
        req_video = urllib.request.Request(
            f"http://127.0.0.1:{port}/webhook",
            data=json.dumps({
                "id": test_asset_id,
                "type": "VIDEO",
                "originalPath": str(static_vid),
                "originalFileName": static_vid.name,
            }).encode(),
            headers={"Content-Type": "application/json", "X-Webhook-Secret": "test_secret_123"},
            method="POST"
        )
        with urllib.request.urlopen(req_video, timeout=5) as resp:
            assert resp.status == 202
            data = json.loads(resp.read().decode())
            assert data["status"] == "queued"
            print("   • Webhook accepted: OK (202 Accepted)")

        # Wait for queue to drain
        server.worker_queue.join()

        # Verify asset was classified as static and added to album
        assert ckpt.is_done(test_asset_id) is True
        row = ckpt.get(test_asset_id)
        assert row["decision"] == "static"
        assert test_asset_id in mock_client.album_added
        print(f"   • Asset processed: {test_asset_id} -> STATIC, added to album!")

        # Shutdown test server
        server.shutdown()
        server.server_close()
        print("✅ Webhook Server verified end-to-end!")

        # Test 7: Short Clip Handling (< 1.5s)
        print("\n--- Test 7: Short Clip Handling (< 1.5s) ---")
        short_vid = TEST_DIR / "test_short.mp4"
        cmd_short = [
            "ffmpeg", "-y",
            "-f", "lavfi",
            "-i", "color=c=navy:s=360x640:d=0.8:r=25",
            "-f", "lavfi",
            "-i", "anullsrc=r=44100:cl=stereo",
            "-c:v", "libx264",
            "-c:a", "aac",
            "-shortest",
            "-pix_fmt", "yuv420p",
            str(short_vid),
        ]
        subprocess.run(cmd_short, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        res_short = detect_video(short_vid, thresholds)
        print(f"Short video (0.8s) detection: decision={res_short['decision']}, sampled={res_short['frames_sampled']}")
        assert res_short["frames_sampled"] >= 2, "Expected at least 2 sampled frames"
        assert res_short["decision"] == "static", f"Expected 'static', got {res_short['decision']}"

        out_short_frame = TEST_DIR / "extracted_short.jpg"
        ext_short_res = extract_one_frame(short_vid, out_short_frame)
        assert ext_short_res["status"] == "ok", f"Expected ok extraction, got {ext_short_res}"
        assert out_short_frame.exists() and out_short_frame.stat().st_size > 0
        print("✅ Short clip detection and frame extraction passed!")

        # Test 8: EXIF GPS & UTC Datetime Parsing
        print("\n--- Test 8: EXIF GPS & UTC Datetime Parsing ---")
        from immich_static.exif import deg_to_dms, parse_iso_datetime
        import datetime

        # Test DMS rollover
        d, m, s = deg_to_dms(12.99999999)
        assert s < 60.0, f"Seconds overflowed: {s}"
        assert d == 13.0 and m == 0.0 and s == 0.0, f"Unexpected rollover: {d}, {m}, {s}"

        # Test UTC Z parsing
        _, offset, dt_obj = parse_iso_datetime("2024-09-26T14:30:00.000Z")
        assert dt_obj is not None
        assert dt_obj.tzinfo == datetime.timezone.utc, "Expected UTC timezone-aware datetime"
        assert offset == "+00:00", f"Expected +00:00 offset, got {offset}"
        print("✅ EXIF GPS & UTC Datetime precision passed!")

        # Test 9: Pure Visual Motion Verification
        print("\n--- Test 9: Pure Visual Motion Verification ---")
        res_pure = detect_video(static_vid, thresholds)
        assert res_pure["decision"] == "static"
        print("✅ Visual motion classification passed!")

        # Test 10: Tag-Authoritative Pull & Conflict Resolution
        # Test 10: Album-Authoritative Pull & Conflict Resolution (User Albums Safe)
        print("\n--- Test 10: Album-Authoritative Pull & Conflict Resolution (User Albums Safe) ---")
        from immich_static.sync import pull_immich_to_checkpoint

        class MockAlbumImmichClient:
            def __init__(self):
                self.albums = [
                    {"id": "a-static", "albumName": "[Static] Videos"},
                    {"id": "a-review", "albumName": "[Review] Videos"},
                    {"id": "a-dynamic", "albumName": "[Dynamic] Videos"},
                    {"id": "a-pets", "albumName": "Pets"},
                ]
                self.album_to_assets = {
                    "a-static": {"aid-static", "aid-conflict"},
                    "a-review": set(),
                    "a-dynamic": {"aid-dynamic", "aid-conflict"},
                    "a-pets": {"aid-static", "aid-conflict", "aid-dynamic"},
                }
                self.removed_album = []
                self.added_album = []

            def get_albums(self): return self.albums
            def get_album_assets(self, aid): return set(self.album_to_assets.get(aid, set()))
            def remove_assets_from_album(self, aid, aids):
                self.removed_album.append((aid, aids))
                for a in aids:
                    self.album_to_assets.get(aid, set()).discard(a)
                return len(aids)
            def add_assets_to_album(self, aid, aids):
                self.added_album.append((aid, aids))
                for a in aids:
                    self.album_to_assets.setdefault(aid, set()).add(a)
                return len(aids), aids

        test_ckpt_file = TEST_DIR / "test_album_pull.sqlite"
        t_ckpt = Checkpoint(test_ckpt_file)
        t_ckpt.clear()

        # Existing synced static video
        t_ckpt.record("aid-static", {"asset_id": "aid-static", "decision": "static", "synced_album": "[Static] Videos", "synced_at": "2026-10-01"})
        # Conflicted video (present in both Static & Dynamic, PLUS user album 'Pets')
        t_ckpt.record("aid-conflict", {"asset_id": "aid-conflict", "decision": "static", "synced_album": "[Static] Videos", "synced_at": "2026-10-01"})
        # Newly detected video waiting for initial sync
        t_ckpt.record("aid-newly-detected", {"asset_id": "aid-newly-detected", "decision": "static", "synced_album": None, "synced_at": None})

        mock_album_client = MockAlbumImmichClient()
        pull_immich_to_checkpoint(mock_album_client, t_ckpt, dry_run=False)

        assert t_ckpt.get("aid-static")["decision"] == "static"
        assert t_ckpt.get("aid-conflict")["decision"] == "review", "Conflicted asset should resolve to review"
        # Removed from static and dynamic classification albums
        assert ("a-static", ["aid-conflict"]) in mock_album_client.removed_album
        assert ("a-dynamic", ["aid-conflict"]) in mock_album_client.removed_album
        # Added to review album
        assert ("a-review", ["aid-conflict"]) in mock_album_client.added_album
        # User album 'Pets' MUST NOT BE TOUCHED
        for aid_rem, _ in mock_album_client.removed_album:
            assert aid_rem != "a-pets", "User album 'Pets' must never be modified by conflict resolution!"
        assert "aid-conflict" in mock_album_client.album_to_assets["a-pets"], "User album 'Pets' must still contain the video!"
        assert t_ckpt.get("aid-newly-detected")["decision"] == "static", "Newly detected unsynced video must remain untouched"
        print("✅ Album-authoritative pull, conflict resolution, and user album safety verified!")

        # Test 11: On-Demand Webhook Pull Endpoint (/webhook/pull)
        print("\n--- Test 11: On-Demand Webhook Pull Endpoint (/webhook/pull) ---")
        pull_server = WebhookServer(
            ("127.0.0.1", 0),
            WebhookRequestHandler,
            client=mock_album_client,
            ckpt=t_ckpt,
            thresholds=thresholds,
            folder=TEST_DIR,
            remote_prefix=None,
            local_prefix=None,
            secret="test_secret_123",
            dry_run=False,
        )
        pull_port = pull_server.server_address[1]
        pull_server_thread = threading.Thread(target=pull_server.serve_forever, daemon=True)
        pull_server_thread.start()
        pull_worker_thread = threading.Thread(target=_worker_loop, args=(pull_server, 1), daemon=True)
        pull_worker_thread.start()

        # Simulate user moving aid-static from [Static] Videos to [Dynamic] Videos in Immich UI
        mock_album_client.album_to_assets["a-static"].discard("aid-static")
        mock_album_client.album_to_assets["a-dynamic"].add("aid-static")

        req_pull = urllib.request.Request(
            f"http://127.0.0.1:{pull_port}/webhook/pull",
            headers={"Content-Type": "application/json", "X-Webhook-Secret": "test_secret_123"},
            data=b"{}",
            method="POST"
        )
        with urllib.request.urlopen(req_pull, timeout=5) as resp:
            assert resp.status == 200
            data = json.loads(resp.read().decode())
            assert data["status"] == "ok"
            print("   • On-demand /webhook/pull accepted: OK (200 OK)")

        # Verify aid-static was updated to dynamic in SQLite
        assert t_ckpt.get("aid-static")["decision"] == "dynamic"
        assert t_ckpt.get("aid-static")["user_curated"] == 1
        print("   • On-demand album pull synced correctly: [STATIC] ➔ [DYNAMIC] in SQLite!")

        pull_server.shutdown()
        pull_server.server_close()
        print("✅ On-demand /webhook/pull verified end-to-end!")

        # Test 12: Precision Frame Extraction Endpoint (/api/extract-frame) & Status API (/api/status)
        print("\n--- Test 12: Precision Frame Extraction Endpoint & Status API ---")
        api_client = MockImmichClient()
        api_server = WebhookServer(
            ("127.0.0.1", 0),
            WebhookRequestHandler,
            client=api_client,
            ckpt=ckpt,
            thresholds=thresholds,
            folder=TEST_DIR,
            remote_prefix=None,
            local_prefix=None,
            secret="test-secret-456",
            extract_dir=TEST_DIR / "api_frames",
        )
        api_port = api_server.server_address[1]
        api_thread = threading.Thread(target=api_server.serve_forever, daemon=True)
        api_thread.start()

        # 1. Test /api/status
        req_status = urllib.request.Request(f"http://127.0.0.1:{api_port}/api/status")
        with urllib.request.urlopen(req_status, timeout=5) as resp:
            assert resp.status == 200
            s_data = json.loads(resp.read().decode())
            assert s_data["status"] == "ok"
            assert s_data["immich_connected"] is True
            print("   • GET /api/status: OK (immich_connected=True)")

        # 2. Test OPTIONS preflight for CORS
        req_opt = urllib.request.Request(f"http://127.0.0.1:{api_port}/api/extract-frame", method="OPTIONS")
        with urllib.request.urlopen(req_opt, timeout=5) as resp:
            assert resp.status == 204
            assert resp.headers.get("Access-Control-Allow-Origin") == "*"
            assert "POST" in resp.headers.get("Access-Control-Allow-Methods", "")
            print("   • OPTIONS /api/extract-frame: OK (CORS headers verified)")

        # 3. Test POST /api/extract-frame (Exact seek + Auto-upload + Album)
        extract_payload = json.dumps({
            "asset_id": "test-video-asset-uuid-123",
            "timestamp": 2.5,
            "mode": "exact",
            "format": "jpg",
            "quality": 95,
            "upload_to_immich": True,
            "target_album_id": "test-album-xyz",
        }).encode("utf-8")
        req_extract = urllib.request.Request(
            f"http://127.0.0.1:{api_port}/api/extract-frame",
            data=extract_payload,
            headers={"Content-Type": "application/json", "X-Webhook-Secret": "test-secret-456"},
            method="POST",
        )
        with urllib.request.urlopen(req_extract, timeout=10) as resp:
            assert resp.status == 200
            ext_data = json.loads(resp.read().decode())
            assert ext_data["status"] == "ok"
            assert ext_data["asset_id"] == "test-video-asset-uuid-123"
            assert ext_data["mode"] == "exact"
            assert ext_data["image_data"].startswith("data:image/jpeg;base64,")
            assert ext_data["uploaded_asset"]["id"] == "uploaded-asset-uuid-789"
            assert "test-album-xyz" in api_client.album_added or "uploaded-asset-uuid-789" in api_client.album_added
            assert Path(ext_data["output_path"]).exists()
            print("   • POST /api/extract-frame (exact + upload + album): OK")

        # 4. Test POST /api/extract-frame (Smart Sharp mode)
        sharp_payload = json.dumps({
            "asset_id": "test-video-asset-uuid-123",
            "timestamp": 3.0,
            "mode": "smart_sharp",
            "window_s": 0.5,
            "format": "jpg",
        }).encode("utf-8")
        req_sharp = urllib.request.Request(
            f"http://127.0.0.1:{api_port}/api/extract-frame",
            data=sharp_payload,
            headers={"Content-Type": "application/json", "X-Webhook-Secret": "test-secret-456"},
            method="POST",
        )
        with urllib.request.urlopen(req_sharp, timeout=10) as resp:
            assert resp.status == 200
            sharp_data = json.loads(resp.read().decode())
            assert sharp_data["status"] == "ok"
            assert sharp_data["mode"] == "smart_sharp"
            assert sharp_data["sharpness"] > 0
            assert sharp_data["image_data"].startswith("data:image/jpeg;base64,")
            print("   • POST /api/extract-frame (smart_sharp): OK")

        api_server.shutdown()
        api_server.server_close()
        print("✅ Precision frame extraction endpoint and status API verified end-to-end!")

        # Test 13: Separate Video Editor Server, FFmpeg Transform, Metadata & Replacement
        print("\n--- Test 13: Video Editor Server, Metadata Preservation & Replacement ---")
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
        from immich_static.client import ImmichClient
        from immich_static.editor import EditorService, EditorStore
        from immich_static.editor_server import EditorHTTPServer, EditorRequestHandler
        from immich_static.exif import probe_video

        # Create a synthetic source video with creation_time, GPS location, and audio
        editor_src = TEST_DIR / "editor_source_vid.mp4"
        subprocess.run([
            "ffmpeg", "-y",
            "-f", "lavfi", "-i", "testsrc2=size=640x360:rate=25:duration=4",
            "-f", "lavfi", "-i", "anullsrc=r=44100:cl=stereo",
            "-metadata", "creation_time=2024-06-15T10:20:30Z",
            "-metadata", "location=+37.7749-122.4194/",
            "-c:v", "libx264", "-c:a", "aac", "-shortest", "-pix_fmt", "yuv420p",
            str(editor_src),
        ], check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

        old_id = "orig-video-uuid-111"
        new_id = "edited-video-uuid-222"
        mock_state = {
            "assets": {
                old_id: {
                    "id": old_id,
                    "type": "VIDEO",
                    "originalPath": str(editor_src),
                    "originalFileName": "editor_source_vid.mp4",
                    "originalMimeType": "video/mp4",
                    "checksum": "abc-123",
                    "fileCreatedAt": "2024-06-15T10:20:30.000Z",
                    "fileModifiedAt": "2024-06-15T10:20:30.000Z",
                    "localDateTime": "2024-06-15T10:20:30.000Z",
                    "isFavorite": True,
                    "isArchived": False,
                    "visibility": "timeline",
                    "tags": [{"id": "tag-1", "name": "travel"}, {"id": "tag-2", "name": "family"}],
                    "exifInfo": {
                        "dateTimeOriginal": "2024-06-15T10:20:30.000Z",
                        "latitude": 37.7749,
                        "longitude": -122.4194,
                        "description": "Golden Gate test clip",
                        "make": "Google",
                        "model": "Pixel 8",
                    },
                }
            },
            "albums": {
                "alb-1": {"id": "alb-1", "albumName": "Vacation", "assets": {old_id}},
                "alb-2": {"id": "alb-2", "albumName": "Favorites Archive", "assets": {old_id}},
            },
            "uploads": 0,
            "trashed": [],
            "copied": [],
        }

        class MockImmichHandler(BaseHTTPRequestHandler):
            def log_message(self, fmt, *a): pass
            def _send(self, code, obj):
                raw = json.dumps(obj).encode("utf-8")
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def do_GET(self):
                if self.path == "/api/server/version":
                    return self._send(200, {"major": 3, "minor": 0, "patch": 0})
                if self.path.startswith("/api/albums?assetId="):
                    aid = self.path.split("assetId=", 1)[1]
                    albs = [{"id": k, "albumName": v["albumName"]} for k, v in mock_state["albums"].items() if aid in v["assets"]]
                    return self._send(200, albs)
                if self.path.startswith("/api/assets/"):
                    aid = self.path.split("/api/assets/", 1)[1].split("?")[0]
                    asset = mock_state["assets"].get(aid)
                    return self._send(200, asset) if asset else self._send(404, {"error": "not found"})
                return self._send(404, {"error": "unknown"})

            def do_POST(self):
                length = int(self.headers.get("Content-Length", 0))
                raw_body = self.rfile.read(length)
                if self.path == "/api/assets":
                    body_text = raw_body.decode("latin1")
                    import re as _re
                    m_dur = _re.search(r'name="duration"\r\n\r\n([^\r\n]+)', body_text)
                    if m_dur:
                        assert m_dur.group(1).isdigit(), f"Expected numeric ms duration, got {m_dur.group(1)!r}"
                    mock_state["uploads"] += 1
                    mock_state["assets"][new_id] = {
                        "id": new_id,
                        "type": "VIDEO",
                        "originalFileName": "editor_source_vid_edited.mp4",
                        "fileCreatedAt": "2024-06-15T10:20:30.000Z",
                        "isFavorite": False,
                        "tags": [],
                        "exifInfo": {},
                    }
                    return self._send(201, {"id": new_id, "status": "created"})
                return self._send(404, {"error": "unknown"})

            def do_PUT(self):
                length = int(self.headers.get("Content-Length", 0))
                body = json.loads(self.rfile.read(length).decode("utf-8")) if length else {}
                if self.path == "/api/assets/copy":
                    mock_state["copied"].append(body)
                    return self._send(200, {"ok": True})
                if self.path.startswith("/api/albums/") and self.path.endswith("/assets"):
                    alb_id = self.path.split("/api/albums/", 1)[1].split("/assets")[0]
                    for aid in body.get("ids", []):
                        mock_state["albums"][alb_id]["assets"].add(aid)
                    return self._send(200, [{"id": aid, "success": True} for aid in body.get("ids", [])])
                if self.path.startswith("/api/tags/") and self.path.endswith("/assets"):
                    tid = self.path.split("/api/tags/", 1)[1].split("/assets")[0]
                    for aid in body.get("ids", []):
                        a = mock_state["assets"][aid]
                        if not any(t["id"] == tid for t in a["tags"]):
                            a["tags"].append({"id": tid, "name": tid})
                    return self._send(200, [{"id": aid, "success": True} for aid in body.get("ids", [])])
                if self.path.startswith("/api/assets/"):
                    aid = self.path.split("/api/assets/", 1)[1]
                    a = mock_state["assets"][aid]
                    for k in ("isFavorite", "visibility", "isArchived"):
                        if k in body:
                            a[k] = body[k]
                    for k in ("dateTimeOriginal", "description", "latitude", "longitude", "rating"):
                        if k in body:
                            a.setdefault("exifInfo", {})[k] = body[k]
                    return self._send(200, a)
                return self._send(404, {"error": "unknown"})

            def do_DELETE(self):
                length = int(self.headers.get("Content-Length", 0))
                body = json.loads(self.rfile.read(length).decode("utf-8")) if length else {}
                if self.path == "/api/assets":
                    assert body.get("force") is False, "Expected soft-delete (Trash), got force=True!"
                    mock_state["trashed"].extend(body.get("ids", []))
                    return self._send(200, {"ok": True})
                return self._send(404, {"error": "unknown"})

        mock_immich = ThreadingHTTPServer(("127.0.0.1", 0), MockImmichHandler)
        mock_port = mock_immich.server_address[1]
        threading.Thread(target=mock_immich.serve_forever, daemon=True).start()

        editor_client = ImmichClient(f"http://127.0.0.1:{mock_port}", "mock-key")
        editor_store = EditorStore(TEST_DIR / "editor_jobs.sqlite")
        editor_svc = EditorService(
            client=editor_client,
            store=editor_store,
            work_dir=TEST_DIR / "editor_work",
            folder=TEST_DIR,
            ffmpeg_threads=2,
            trash_original=True,
        )
        editor_svc.start_worker()
        editor_http = EditorHTTPServer(("127.0.0.1", 0), EditorRequestHandler, editor_service=editor_svc, secret="ed-secret")
        ed_port = editor_http.server_address[1]
        threading.Thread(target=editor_http.serve_forever, daemon=True).start()

        try:
            # 1. Probe asset
            req_probe = urllib.request.Request(
                f"http://127.0.0.1:{ed_port}/api/editor/assets/{old_id}",
                headers={"X-Webhook-Secret": "ed-secret"},
            )
            with urllib.request.urlopen(req_probe, timeout=10) as resp:
                probe_data = json.loads(resp.read().decode())
                assert probe_data["width"] == 640 and probe_data["height"] == 360
                assert probe_data["sourceMode"] == "local_mount"
                assert len(probe_data["albums"]) == 2
                assert len(probe_data["tags"]) == 2
                print("   • GET /api/editor/assets/{id} (local mount + albums/tags): OK")

            # 2. Submit rotate 90° + trim (0.5s -> 2.5s) + crop (on post-rotation 360x640 frame -> 300x500)
            job_payload = json.dumps({
                "assetId": old_id,
                "operations": {
                    "rotation": 90,
                    "trim": {"start": 0.5, "end": 2.5},
                    "crop": {"x": 20, "y": 40, "width": 300, "height": 500},
                },
                "output": {"format": "mp4", "quality": "balanced"},
            }).encode("utf-8")
            req_job = urllib.request.Request(
                f"http://127.0.0.1:{ed_port}/api/editor/jobs",
                data=job_payload,
                headers={"Content-Type": "application/json", "X-Webhook-Secret": "ed-secret"},
                method="POST",
            )
            with urllib.request.urlopen(req_job, timeout=10) as resp:
                assert resp.status == 202
                job_id = json.loads(resp.read().decode())["jobId"]

            # Poll until ready_to_commit
            job_state = None
            for _ in range(60):
                req_get = urllib.request.Request(
                    f"http://127.0.0.1:{ed_port}/api/editor/jobs/{job_id}",
                    headers={"X-Webhook-Secret": "ed-secret"},
                )
                with urllib.request.urlopen(req_get, timeout=5) as resp:
                    job_state = json.loads(resp.read().decode())
                if job_state["status"] in ("ready_to_commit", "failed"):
                    break
                time.sleep(0.25)

            assert job_state and job_state["status"] == "ready_to_commit", f"Unexpected job state: {job_state}"
            assert job_state["result"]["width"] == 300
            assert job_state["result"]["height"] == 500
            assert abs(job_state["result"]["duration"] - 2.0) < 0.35

            # Check container metadata on processed MP4
            out_meta = probe_video(Path(job_state["output_path"]))
            assert out_meta.creation_time and "2024-06-15" in out_meta.creation_time, f"Lost creation_time: {out_meta.creation_time}"
            assert out_meta.latitude is not None and abs(out_meta.latitude - 37.7749) < 0.01
            print("   • FFmpeg rotate+crop+trim + container timestamps/GPS preserved: OK")

            # 3. Preview streaming with Range header (206 Partial Content), previewToken, suffix Range & HEAD
            preview_tok = job_state.get("previewToken")
            assert preview_tok, "Expected job-scoped previewToken when secret is configured"
            req_prev = urllib.request.Request(
                f"http://127.0.0.1:{ed_port}/api/editor/jobs/{job_id}/preview?token={preview_tok}",
                headers={"Range": "bytes=0-511"},
            )
            with urllib.request.urlopen(req_prev, timeout=5) as resp:
                assert resp.status == 206
                assert len(resp.read()) == 512

            req_suffix = urllib.request.Request(
                f"http://127.0.0.1:{ed_port}/api/editor/jobs/{job_id}/preview?token={preview_tok}",
                headers={"Range": "bytes=-100"},
            )
            with urllib.request.urlopen(req_suffix, timeout=5) as resp:
                assert resp.status == 206
                assert len(resp.read()) == 100

            req_head = urllib.request.Request(
                f"http://127.0.0.1:{ed_port}/api/editor/jobs/{job_id}/preview?token={preview_tok}",
                method="HEAD",
            )
            with urllib.request.urlopen(req_head, timeout=5) as resp:
                assert resp.status == 200
                assert int(resp.headers.get("Content-Length", "0")) > 512
            print("   • GET/HEAD /api/editor/jobs/{id}/preview (previewToken, Range & suffix Range 206): OK")

            # Verify invalid JSON on /commit returns 400 (not 409)
            req_bad_commit = urllib.request.Request(
                f"http://127.0.0.1:{ed_port}/api/editor/jobs/{job_id}/commit",
                data=b"{bad-json",
                headers={"Content-Type": "application/json", "X-Webhook-Secret": "ed-secret"},
                method="POST",
            )
            try:
                urllib.request.urlopen(req_bad_commit, timeout=5)
                assert False, "Expected HTTP 400 on invalid JSON body"
            except urllib.error.HTTPError as e:
                assert e.code == 400, f"Expected 400 Bad Request, got {e.code}"
                print("   • POST /api/editor/jobs/{id}/commit malformed JSON -> 400: OK")

            # 4. Commit replacement & verify idempotency
            req_commit = urllib.request.Request(
                f"http://127.0.0.1:{ed_port}/api/editor/jobs/{job_id}/commit",
                data=json.dumps({"trashOriginal": True}).encode("utf-8"),
                headers={"Content-Type": "application/json", "X-Webhook-Secret": "ed-secret"},
                method="POST",
            )
            with urllib.request.urlopen(req_commit, timeout=15) as resp:
                commit_res = json.loads(resp.read().decode())
                assert commit_res["status"] == "completed"
                assert commit_res["newAssetId"] == new_id
                assert commit_res["reconcile"]["albumsRestored"] == 2
                assert commit_res["reconcile"]["tagsRestored"] == 2
                assert commit_res["reconcile"]["verified"] is True

            # Verify mock Immich state
            assert old_id in mock_state["trashed"]
            assert new_id in mock_state["albums"]["alb-1"]["assets"]
            assert new_id in mock_state["albums"]["alb-2"]["assets"]
            assert len(mock_state["assets"][new_id]["tags"]) == 2
            assert mock_state["assets"][new_id]["isFavorite"] is True
            assert mock_state["assets"][new_id]["exifInfo"]["description"] == "Golden Gate test clip"
            assert mock_state["assets"][new_id]["exifInfo"]["dateTimeOriginal"] == "2024-06-15T10:20:30.000Z"

            # Re-running commit must be idempotent (uploads still == 1)
            with urllib.request.urlopen(req_commit, timeout=10) as resp:
                idem_res = json.loads(resp.read().decode())
                assert idem_res["newAssetId"] == new_id
            assert mock_state["uploads"] == 1
            print("   • POST /api/editor/jobs/{id}/commit (metadata, albums, tags, trash, idempotency): OK")

            # 5. Test lossless orientation + trim + removeAudio (no crop -> stream copy!)
            lossless_job = editor_svc.submit_job(
                asset_id=old_id,
                operations={
                    "rotation": 90,
                    "trim": {"start": 0.5, "end": 3.0},
                    "removeAudio": True,
                },
                output={"format": "mp4", "quality": "balanced", "lossless": True},
                enqueue=False,
            )
            done_lossless = editor_svc.process_job(lossless_job["job_id"])
            res_ll = done_lossless["result"]
            assert res_ll["lossless"] is True, f"Expected lossless=True, got {res_ll}"
            assert res_ll["audioRemoved"] is True
            assert res_ll["hasAudio"] is False, "Expected audio track to be removed"
            assert res_ll["rotation"] == 90, f"Expected 90° CW rotation metadata, got {res_ll['rotation']}"
            assert res_ll["width"] == 360 and res_ll["height"] == 640
            print("   • Lossless orientation + trim + removeAudio (-c:v copy -an): OK")
        finally:
            editor_svc.stop_worker()
            editor_http.shutdown()
            editor_http.server_close()
            mock_immich.shutdown()
            mock_immich.server_close()

        # Test 14: Video Editor Safety Guards, Rotated Source & Cached API Download
        print("\n--- Test 14: Video Editor Safety Guards, Rotated Source & API Cache ---")
        from immich_static.editor import resolve_editor_asset_path

        # Path prefix boundary check (/mnt/media must not match /mnt/media2)
        assert resolve_editor_asset_path(
            {"originalPath": "/mnt/media2/clip.mp4"},
            remote_prefix="/mnt/media",
            local_prefix=str(TEST_DIR),
        ) is None

        # Create a portrait video with Display Matrix rotation=90 and NO audio track
        rot_raw = TEST_DIR / "rotated_raw_tmp.mp4"
        rot_src = TEST_DIR / "rotated_no_audio.mp4"
        subprocess.run([
            "ffmpeg", "-y",
            "-f", "lavfi", "-i", "testsrc2=size=480x320:rate=25:duration=2",
            "-c:v", "libx264", "-pix_fmt", "yuv420p",
            str(rot_raw),
        ], check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        subprocess.run([
            "ffmpeg", "-y",
            "-display_rotation", "90",
            "-i", str(rot_raw),
            "-c", "copy",
            str(rot_src),
        ], check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

        dl_state = {"downloads": 0, "upload_mode": "duplicate", "trashed": [], "fail_fav": False}
        rot_id = "rot-vid-111"
        dup_id = "other-existing-999"

        class SafetyMockHandler(BaseHTTPRequestHandler):
            def log_message(self, fmt, *a): pass
            def _send(self, code, obj):
                raw = json.dumps(obj).encode("utf-8")
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def do_GET(self):
                if self.path == "/api/server/version":
                    return self._send(200, {"major": 3, "minor": 0, "patch": 0})
                if self.path == f"/api/assets/{rot_id}":
                    return self._send(200, {
                        "id": rot_id,
                        "type": "VIDEO",
                        "originalPath": "/nonexistent/path/rotated_no_audio.mp4",
                        "originalFileName": "rotated_no_audio.mp4",
                        "fileCreatedAt": "2024-07-01T12:00:00.000Z",
                        "isFavorite": True,
                        "tags": [],
                        "exifInfo": {"dateTimeOriginal": "2024-07-01T12:00:00.000Z"},
                    })
                if self.path == f"/api/assets/{rot_id}/original":
                    dl_state["downloads"] += 1
                    data = rot_src.read_bytes()
                    self.send_response(200)
                    self.send_header("Content-Type", "video/mp4")
                    self.send_header("Content-Length", str(len(data)))
                    self.end_headers()
                    self.wfile.write(data)
                    return
                if self.path.startswith("/api/albums?assetId="):
                    return self._send(200, [])
                if self.path == f"/api/assets/{dup_id}":
                    return self._send(200, {
                        "id": dup_id,
                        "type": "VIDEO",
                        "isFavorite": False,
                        "tags": [],
                        "exifInfo": {},
                    })
                return self._send(404, {"error": "not found"})

            def do_POST(self):
                length = int(self.headers.get("Content-Length", 0))
                _ = self.rfile.read(length)
                if self.path == "/api/assets":
                    if dl_state["upload_mode"] == "duplicate":
                        return self._send(200, {"id": dup_id, "status": "duplicate"})
                    return self._send(201, {"id": dup_id, "status": "created"})
                return self._send(404, {"error": "unknown"})

            def do_PUT(self):
                length = int(self.headers.get("Content-Length", 0))
                _ = self.rfile.read(length)
                return self._send(200, {"ok": True})

            def do_DELETE(self):
                length = int(self.headers.get("Content-Length", 0))
                body = json.loads(self.rfile.read(length).decode("utf-8")) if length else {}
                dl_state["trashed"].extend(body.get("ids", []))
                return self._send(200, {"ok": True})

        safety_immich = ThreadingHTTPServer(("127.0.0.1", 0), SafetyMockHandler)
        s_port = safety_immich.server_address[1]
        threading.Thread(target=safety_immich.serve_forever, daemon=True).start()

        s_client = ImmichClient(f"http://127.0.0.1:{s_port}", "k")
        s_store = EditorStore(TEST_DIR / "editor_safety.sqlite")
        s_svc = EditorService(
            client=s_client,
            store=s_store,
            work_dir=TEST_DIR / "editor_safety_work",
            folder=None,  # Force API download path
            ffmpeg_threads=2,
            trash_original=True,
        )
        # Also verify unauthenticated server does NOT send wildcard CORS to arbitrary web origin
        pub_http = EditorHTTPServer(("127.0.0.1", 0), EditorRequestHandler, editor_service=s_svc, secret=None)
        pub_port = pub_http.server_address[1]
        threading.Thread(target=pub_http.serve_forever, daemon=True).start()

        try:
            req_cors = urllib.request.Request(
                f"http://127.0.0.1:{pub_port}/health",
                headers={"Origin": "https://evil.example"},
            )
            with urllib.request.urlopen(req_cors, timeout=5) as resp:
                assert resp.headers.get("Access-Control-Allow-Origin") != "*", "Unauthenticated server must not expose * CORS"
            print("   • Unauthenticated CORS wildcard blocked for arbitrary origins: OK")

            # Probe + submit + process should download via API only ONCE (cached)
            probe = s_svc.probe_asset(rot_id)
            assert probe["sourceMode"] == "api_download"
            assert probe["hasAudio"] is False
            assert probe["width"] == 320 and probe["height"] == 480, f"Expected display 320x480, got {probe}"

            job2 = s_svc.submit_job(rot_id, operations={"rotation": 90}, enqueue=False)
            done2 = s_svc.process_job(job2["job_id"])
            assert done2["status"] == "ready_to_commit"
            assert done2["result"]["width"] == 480 and done2["result"]["height"] == 320, f"Expected 480x320 after rotating 320x480 by 90°, got {done2['result']}"
            assert dl_state["downloads"] == 1, f"Expected 1 cached API download, got {dl_state['downloads']}"
            print("   • Rotated no-audio video + single cached API download: OK")

            # 1. Duplicate upload response must abort BEFORE trashing
            try:
                s_svc.commit_job(job2["job_id"], trash_original=True)
                assert False, "Expected duplicate upload to abort commit"
            except RuntimeError as e:
                assert "duplicate" in str(e).lower()
            assert not dl_state["trashed"], "Original was trashed despite duplicate abort!"

            # 2. Metadata verification failure (isFavorite mismatch) must abort BEFORE trashing
            dl_state["upload_mode"] = "created"
            try:
                s_svc.commit_job(job2["job_id"], trash_original=True)
                assert False, "Expected metadata mismatch to abort commit"
            except RuntimeError as e:
                assert "mismatchedFields" in str(e) and "isFavorite" in str(e)
            assert not dl_state["trashed"], "Original was trashed despite verification failure!"
            print("   • Duplicate upload & metadata verification aborts protect original: OK")

            # 3. Secret-enabled server must NOT allow wildcard CORS or ?secret= query param
            sec_http = EditorHTTPServer(("127.0.0.1", 0), EditorRequestHandler, editor_service=s_svc, secret="top-secret")
            sec_port = sec_http.server_address[1]
            threading.Thread(target=sec_http.serve_forever, daemon=True).start()
            try:
                req_evil = urllib.request.Request(
                    f"http://127.0.0.1:{sec_port}/health",
                    headers={"Origin": "https://evil.example"},
                )
                with urllib.request.urlopen(req_evil, timeout=5) as resp:
                    assert resp.headers.get("Access-Control-Allow-Origin") is None

                req_ext = urllib.request.Request(
                    f"http://127.0.0.1:{sec_port}/health",
                    headers={"Origin": "chrome-extension://abcdefghijklmnop"},
                )
                with urllib.request.urlopen(req_ext, timeout=5) as resp:
                    assert resp.headers.get("Access-Control-Allow-Origin") == "chrome-extension://abcdefghijklmnop"

                req_qs = urllib.request.Request(
                    f"http://127.0.0.1:{sec_port}/api/editor/jobs?secret=top-secret"
                )
                try:
                    urllib.request.urlopen(req_qs, timeout=5)
                    assert False, "Expected 401 when passing ?secret= in query string"
                except urllib.error.HTTPError as e:
                    assert e.code == 401
                print("   • Strict CORS & ?secret= rejection verified: OK")
            finally:
                sec_http.shutdown()
                sec_http.server_close()

            # 4. Crash recovery (committing with new_asset_id already uploaded -> recovery_required -> resume without re-upload)
            s_store.update_job(job2["job_id"], status="committing", new_asset_id=dup_id)
            s_store.upsert_replacement(job2["job_id"], rot_id, state="uploaded", new_asset_id=dup_id)
            recovered_cnt = s_store.recover_interrupted_jobs()
            assert recovered_cnt >= 1
            rec_job = s_store.get_job(job2["job_id"])
            assert rec_job["status"] == "recovery_required"

            # Fix favorite on mock asset so resumed commit passes verification without calling POST /api/assets again
            prev_post = safety_immich.RequestHandlerClass
            class RecoveryMockHandler(SafetyMockHandler):
                def do_GET(self):
                    if self.path == f"/api/assets/{dup_id}":
                        return self._send(200, {
                            "id": dup_id,
                            "type": "VIDEO",
                            "isFavorite": True,
                            "tags": [],
                            "exifInfo": {"dateTimeOriginal": "2024-07-01T12:00:00.000Z"},
                        })
                    return super().do_GET()
                def do_POST(self):
                    raise AssertionError("Crash recovery resume must NOT re-upload via POST /api/assets!")
            safety_immich.RequestHandlerClass = RecoveryMockHandler
            resumed = s_svc.commit_job(job2["job_id"], trash_original=True)
            assert resumed["status"] == "completed"
            assert resumed["newAssetId"] == dup_id
            assert rot_id in dl_state["trashed"]
            print("   • Crash recovery resume (no duplicate upload): OK")

            # 5. Chained lossless rotation pixel verification (90° CW source + 90° CW edit => 180° CW; + 270° CW => 0°)
            from PIL import Image
            px_raw = TEST_DIR / "px_raw.mp4"
            px_cw90 = TEST_DIR / "px_cw90.mp4"
            px_180 = TEST_DIR / "px_180.mp4"
            px_0 = TEST_DIR / "px_0.mp4"
            px_png180 = TEST_DIR / "px_180.png"
            px_png0 = TEST_DIR / "px_0.png"
            subprocess.run([
                "ffmpeg", "-y", "-f", "lavfi", "-i", "color=c=black:s=320x180:d=1",
                "-vf", "drawbox=x=0:y=0:w=80:h=40:color=yellow:t=fill",
                "-c:v", "libx264", "-pix_fmt", "yuv420p", str(px_raw),
            ], check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            subprocess.run([
                "ffmpeg", "-y", "-display_rotation:v:0", "-90", "-i", str(px_raw), "-c", "copy", str(px_cw90),
            ], check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            from immich_static.editor import build_ffmpeg_command
            from immich_static.exif import probe_video as _probe_v
            meta_cw90 = _probe_v(px_cw90)
            assert meta_cw90.rotation == 90, f"Expected CW 90, got {meta_cw90.rotation}"
            cmd_180 = build_ffmpeg_command(
                px_cw90, px_180, {"rotation": 90, "trim": None, "crop": None, "removeAudio": False},
                {"format": "mp4", "quality": "balanced", "crf": 20, "lossless": True},
                has_audio=False, input_rotation=meta_cw90.rotation, lossless=True,
            )
            subprocess.run(cmd_180, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            subprocess.run(["ffmpeg", "-y", "-i", str(px_180), "-vframes", "1", str(px_png180)], check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            im180 = Image.open(px_png180).convert("RGB")
            assert im180.size == (320, 180) and im180.getpixel((im180.width - 15, im180.height - 15))[0] > 200
            cmd_0 = build_ffmpeg_command(
                px_cw90, px_0, {"rotation": 270, "trim": None, "crop": None, "removeAudio": False},
                {"format": "mp4", "quality": "balanced", "crf": 20, "lossless": True},
                has_audio=False, input_rotation=meta_cw90.rotation, lossless=True,
            )
            subprocess.run(cmd_0, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            subprocess.run(["ffmpeg", "-y", "-i", str(px_0), "-vframes", "1", str(px_png0)], check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            im0 = Image.open(px_png0).convert("RGB")
            assert im0.size == (320, 180) and im0.getpixel((15, 15))[0] > 200
            print("   • Chained lossless rotation pixel verification (90->180 & 90->0): OK")

            # 6. Cancel cleanup, TTL cleanup (preserving recovery_required), & owner boundary
            owner_svc = EditorService(
                client=s_client, store=s_store, work_dir=TEST_DIR / "editor_safety_work",
                allowed_owner_id="different-user-999",
            )
            try:
                owner_svc._check_owner({"id": rot_id, "ownerId": "owner-123"})
                assert False, "Expected PermissionError for mismatched ownerId"
            except PermissionError:
                pass

            cancel_job = s_svc.submit_job(rot_id, operations={"rotation": 180}, enqueue=False)
            s_svc.process_job(cancel_job["job_id"])
            c_dir = TEST_DIR / "editor_safety_work" / cancel_job["job_id"]
            assert c_dir.is_dir()
            s_svc.cancel_job(cancel_job["job_id"])
            assert not c_dir.exists(), "Cancelled job directory must be cleaned up"

            # Create one stale ready_to_commit dir and one protected recovery_required dir
            stale_j = s_svc.submit_job(rot_id, operations={"rotation": 90}, enqueue=False)
            s_svc.process_job(stale_j["job_id"])
            prot_j = s_svc.submit_job(rot_id, operations={"rotation": 270}, enqueue=False)
            s_svc.process_job(prot_j["job_id"])
            with s_store._get_conn() as _conn:
                _conn.execute("UPDATE editor_jobs SET updated_at = '2020-01-01T00:00:00Z' WHERE job_id = ?", (stale_j["job_id"],))
                _conn.execute("UPDATE editor_jobs SET status = 'recovery_required', updated_at = '2020-01-01T00:00:00Z' WHERE job_id = ?", (prot_j["job_id"],))
                _conn.commit()
            s_svc.cleanup_stale_jobs(max_age_hours=1.0)
            assert not (TEST_DIR / "editor_safety_work" / stale_j["job_id"]).exists()
            assert (TEST_DIR / "editor_safety_work" / prot_j["job_id"]).exists()
            print("   • Owner boundary, cancel cleanup & TTL sweep (recovery_required protected): OK")

            # 7. Async commit endpoint (POST /commit {async: true} -> 202 -> poll completed)
            async_http = EditorHTTPServer(("127.0.0.1", 0), EditorRequestHandler, editor_service=s_svc, secret="a-sec")
            a_port = async_http.server_address[1]
            threading.Thread(target=async_http.serve_forever, daemon=True).start()
            try:
                safety_immich.RequestHandlerClass = SafetyMockHandler
                dl_state["upload_mode"] = "created"
                # Return matching favorite/date on GET /api/assets/dup_id
                class AsyncOkHandler(SafetyMockHandler):
                    def do_GET(self):
                        if self.path == f"/api/assets/{dup_id}":
                            return self._send(200, {
                                "id": dup_id, "type": "VIDEO", "isFavorite": True,
                                "tags": [], "exifInfo": {"dateTimeOriginal": "2024-07-01T12:00:00.000Z"},
                            })
                        return super().do_GET()
                safety_immich.RequestHandlerClass = AsyncOkHandler

                a_job = s_svc.submit_job(rot_id, operations={"rotation": 90}, enqueue=False)
                s_svc.process_job(a_job["job_id"])
                req_ac = urllib.request.Request(
                    f"http://127.0.0.1:{a_port}/api/editor/jobs/{a_job['job_id']}/commit",
                    data=json.dumps({"trashOriginal": True, "async": True}).encode("utf-8"),
                    headers={"Content-Type": "application/json", "X-Webhook-Secret": "a-sec"},
                    method="POST",
                )
                with urllib.request.urlopen(req_ac, timeout=10) as resp:
                    assert resp.status == 202
                final_a = None
                for _ in range(40):
                    req_ag = urllib.request.Request(
                        f"http://127.0.0.1:{a_port}/api/editor/jobs/{a_job['job_id']}",
                        headers={"X-Webhook-Secret": "a-sec"},
                    )
                    with urllib.request.urlopen(req_ag, timeout=5) as resp:
                        final_a = json.loads(resp.read().decode())
                    if final_a["status"] in ("completed", "failed", "recovery_required"):
                        break
                    time.sleep(0.1)
                assert final_a and final_a["status"] == "completed", f"Async commit failed: {final_a}"
                print("   • Async commit endpoint (202 -> completed): OK")
            finally:
                async_http.shutdown()
                async_http.server_close()
        finally:
            pub_http.shutdown()
            pub_http.server_close()
            safety_immich.shutdown()
            safety_immich.server_close()

        print("\n========================================")
        print("🎉 ALL TESTS PASSED SUCCESSFULLY!")
        print("========================================")
    finally:
        cleanup()


def cleanup():
    if TEST_DIR.exists():
        shutil.rmtree(TEST_DIR)


def run_test_cmd(args: Any = None):
    run_tests()


if __name__ == "__main__":
    run_tests()
