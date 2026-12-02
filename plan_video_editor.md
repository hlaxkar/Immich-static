# **Immich Video Editor — Technical Design (Separate Server + Shared `Immich Static Companion` Extension)**

## **Overview**

This plan adds a **Video Editor** using a **separate Python server process** (`immich-static editor-serve` via `immich_static/editor_server.py`) paired with the **same existing `Immich Static Companion` Chrome extension** (`extension/`). It reuses our Python client/mount/EXIF helpers (`ImmichClient`, `resolve_asset_file_path()`, `immich_static/exif.py`) and zero-build MV3 extension bridge (`PROXY_FETCH`), while keeping the live static webhook daemon (`immich-static serve` / `immich-static.service`) and `detection_checkpoint.sqlite` completely isolated and untouched.

| Decision | Implementation |
| --- | --- |
| Architecture | **Separate Python server** (`immich-static editor-serve` on e.g. `:9002`) + **Same Chrome extension** (`extension/`) |
| Backend Runtime | Python 3.9+ (`immich_static/editor_server.py` + `immich_static/editor.py`) |
| Extension Frontend | Existing Chrome MV3 Vanilla JS + Shadow DOM editor overlay (`extension/`) |
| Source Video Access | Zero-download local mount via `resolve_asset_file_path()` + Immich API download fallback |
| Processing Engine | Server-side `ffmpeg` / `ffprobe` (with `-threads` limit) + `exiftool` (optional/recommended) |
| Job Queue & Journal | Separate SQLite WAL database (`EDITOR_DB_PATH=./editor_jobs.sqlite`) |
| Operations | Rotate (`90°`, `180°`, `270°`), Trim (`start`/`end`), Interactive Crop (`x, y, w, h`) |
| Save Behavior | Logical replacement: upload → verify → copy/reconcile all metadata → trash original |

---

## **1. Architecture (Isolated Server, Unified Extension)**

The existing static webhook daemon (`immich-static serve`) and the new video editor server (`immich-static editor-serve`) run as **independent processes** on separate ports and databases, while the Chrome extension provides one unified UI inside Immich:

### **A. Browser Extension (`extension/`)**
Reuses `ImmichCompanionApp` (`extension/content/content.js`), `ShortcutsManager` (`extension/content/shortcuts.js`), `ImmichApi` (`extension/shared/immich-api.js`), and the background service worker (`extension/background/service-worker.js`), adding an Editor backend URL/secret config alongside the existing static backend config:

- **Viewer Detection & Button Injection**: Reuses `isAssetViewerOpen()`, `getCurrentAssetId()`, and `_findActiveVideo()` to add an **Edit Video** button inside `#ist-top-actions` in `[data-testid="asset-viewer-navbar-actions"]` (visible only for videos).
- **Zero-Build Editor Overlay**: Mounts a Shadow DOM modal (`#ist-video-editor-root`) directly in the Immich page using Vanilla JS + scoped CSS (preserving our zero-build unpacked extension workflow—no Vite/React/npm build needed).
- **Interactive Controls**:
  - Video preview (`<video>` element + `<canvas>` crop overlay with drag/resize handles, aspect ratio presets, and live rotation preview).
  - Trim timeline with start/end handles and integration with existing `,` / `.` frame-stepping precision.
  - Job progress polling + explicit **Save & Replace** confirmation dialog showing what metadata/albums/tags will be preserved.
- **Mixed-Content & Auth Safety**: All API calls go through `chrome.runtime.sendMessage({ type: "PROXY_FETCH" })` in `service-worker.js` (whitelisting `immichUrl`, `backendUrl`, and `editorBackendUrl`), using `X-Webhook-Secret` / `Bearer` token (`EDITOR_SECRET` or fallback `WEBHOOK_SECRET`). The Immich API key never leaves the backend for editing operations.

### **B. Separate Python Video Editor Server (`immich_static/editor_server.py`)**
Runs via a dedicated CLI command (`immich-static editor-serve --port 9002`) and optional separate systemd unit (`immich-static-editor.service`), sharing library code from `immich_static/` without touching `immich_static/server.py` or the running static daemon:

- **Zero-Download Source Resolution**: Reuses `resolve_asset_file_path()` (`IMMICH_LIBRARY_PATH` + `IMMICH_REMOTE_PATH_PREFIX` / `IMMICH_LOCAL_PATH_PREFIX`) to read the original video directly from disk without HTTP round-trips, falling back to `ImmichClient.download_asset()` only if the local file is unavailable.
- **Process & CPU Isolation**: Runs a single-concurrency (`MAX_EDIT_WORKERS=1`) worker thread in its own process with capped FFmpeg `-threads` (e.g., `EDITOR_FFMPEG_THREADS=4`), so heavy `libx264` transcoding or server restarts never affect real-time Immich upload webhooks or frame extraction on port 9001.
- **Separate SQLite Job & Replacement Journal**: Persists job state, FFmpeg progress, and replacement recovery records in `EDITOR_DB_PATH` (`./editor_jobs.sqlite`, SQLite WAL), completely separate from `detection_checkpoint.sqlite`.
- **Optional Dedicated API Key**: Supports `EDITOR_IMMICH_API_KEY` (so only the editor process needs `asset.delete` permission) with fallback to `IMMICH_API_KEY`.
- **Metadata & Album/Tag Reconciliation**: Captures a full pre-edit snapshot of the original Immich asset and container metadata, bakes container metadata into the edited MP4, restores Immich DB metadata/albums/tags, verifies integrity, and only then moves the original to Immich Trash.

---

## **2. Logical Replacement & Exact Metadata Preservation**

Immich v3+ treats assets as immutable (`PUT /assets/:id/original` does not exist). Replacing a video therefore means **logical replacement**: uploading a new edited asset (`newAssetId`), transferring **every** piece of metadata and organization state from `oldAssetId`, verifying the result, and trashing `oldAssetId`.

### **2.1 What Must Be Preserved (Full Fidelity Checklist)**

| Category | Fields / Associations | How We Capture & Restore |
| --- | --- | --- |
| **Albums** | All user & classification albums containing `oldAssetId` | Query `GET /api/albums?assetId={oldAssetId}` before replacement; add `newAssetId` via `PUT /api/albums/{albumId}/assets` and verify membership on every album. |
| **Tags** | All Immich tags (`tags[]`) on `oldAssetId` | Read `asset_info["tags"]` from `GET /api/assets/{oldAssetId}`; assign to `newAssetId` via `PUT /api/tags/{tagId}/assets` (and `PUT /api/assets/copy`). |
| **Timestamps & Timezone** | `fileCreatedAt`, `fileModifiedAt`, `localDateTime`, `exifInfo.dateTimeOriginal`, `exifInfo.timeZone` | 1) Preserve QuickTime/MP4 creation timestamps inside the video file (`creation_time`, `com.apple.quicktime.creationdate`) using FFmpeg/ExifTool.<br>2) Pass original `fileCreatedAt` / `fileModifiedAt` in `POST /api/assets`.<br>3) Explicitly patch via `PUT /api/assets/{newAssetId}` (`dateTimeOriginal`, `dateTimeCreated`, etc.) and verify via `GET /api/assets/{newAssetId}`. |
| **GPS & Location** | `latitude`, `longitude`, `altitude`, ISO 6709 `location` | Preserve/re-inject QuickTime location tags in the MP4 container **and** set `latitude`/`longitude` via `PUT /api/assets/{newAssetId}` if Immich didn't parse them or if stripped. |
| **Camera & EXIF** | `make`, `model`, `lensModel`, `fps` / device tags | Copy container tags (`-map_metadata 0` + `exiftool -TagsFromFile` excluding pixel dimensions/orientation/duration) so camera metadata survives in both Immich and downloaded files. |
| **Asset State & Text** | `description`, `isFavorite`, `isArchived` / `visibility`, `rating` | Captured in pre-edit snapshot; restored via `PUT /api/assets/copy` + explicit `PUT /api/assets/{newAssetId}` fallback for any fields `copy` does not transfer in the running Immich version. |
| **`immich-static` Checkpoint** | `detection_checkpoint.sqlite` (optional sync) | All job/audit state stays in `editor_jobs.sqlite`; optionally record/update `newAssetId` in `detection_checkpoint.sqlite` only after commit succeeds (or let webhook classify the edited upload). |

### **2.2 Special Edge Cases to Handle Explicitly**

- **Duplicate / `deviceAssetId` Collision**: `POST /api/assets` must use a fresh unique `deviceAssetId` (e.g., `edit-{old_asset_id[:8]}-{job_id[:8]}`) so Immich does not deduplicate or reject the edited upload. If Immich returns `"status": "duplicate"` unexpectedly, abort before trashing the original.
- **File Naming**: Preserve the original stem with a clean suffix or original filename (e.g., `VID_20261201_edited.mp4` or matching stem if user prefers) while keeping `fileCreatedAt` identical so timeline ordering does not shift.
- **Live Photos / Motion Photos**: If `asset_info` indicates a motion photo companion (`livePhotoVideoId` / hidden companion), warn the user before editing/replacing because replacing the video component changes its `assetId` linkage to the parent image.
- **Stacks**: Check if `oldAssetId` has `stack` metadata (`stack.id`, `stackParentId`); preserve stack membership if supported by the installed Immich API, or warn the user prior to commit.
- **Copy + Verify**: Never rely blindly on `PUT /api/assets/copy` alone—after calling `PUT /api/assets/copy` (which copies supported info like albums/tags/favorite/description), always fetch `GET /api/assets/{newAssetId}` and `GET /api/albums?assetId={newAssetId}` to **explicitly assert** that albums, tags, timestamps, description, favorite status, and coordinates match the pre-edit snapshot before trashing `oldAssetId`.

### **2.3 Safe Replacement State Machine**

1. **Snapshot (`snapshotting`)**: Fetch full `GET /api/assets/{id}`, `GET /api/albums?assetId={id}`, checksum/size/updatedAt of original asset, and probe local file via `ffprobe`. Persist snapshot JSON in SQLite.
2. **Acquire (`resolving` / `downloading`)**: Resolve local path via `resolve_asset_file_path()`. Only download via `ImmichClient.download_asset()` if local mount is absent/unreadable.
3. **Process (`processing`)**: Run `ffmpeg` with `-progress pipe:1` to a temp file in `EDITOR_WORK_DIR/{job_id}/processed.mp4`, updating `editor_jobs.sqlite` progress (`0–100%`).
4. **Embed Container Metadata (`tagging_file`)**: Run `exiftool` (if available, reusing our existing optional `exiftool` dependency) / FFmpeg metadata pass to ensure `CreateDate`, `MediaCreateDate`, `TrackCreateDate`, `Keys:CreationDate`, GPS coordinates, and Make/Model are present and rotation metadata is reset to `0` (pixels already rotated).
5. **Validate (`validating`)**: Run `ffprobe` on `processed.mp4` to verify valid video/audio streams, expected rotated/cropped dimensions, non-zero duration matching trim window, and playable frames.
6. **Ready (`ready_to_commit`)**: User can preview the processed output (`GET /api/editor/jobs/{jobId}/preview`) before clicking **Save & Replace** (or auto-commit if requested).
7. **Commit (`uploading` → `verifying_upload` → `reconciling_metadata` → `trashing_original` → `completed`)**:
   - Check that `oldAssetId` still exists and hasn't been modified (`updatedAt` / `checksum` check).
   - Upload `processed.mp4` via `ImmichClient.upload_asset()` with original `fileCreatedAt` / `fileModifiedAt`.
   - Poll `GET /api/assets/{newAssetId}` until Immich indexes it (or verify checksum/size).
   - Reconcile albums, tags, description, favorite, visibility, timestamps, and GPS; verify every item matches snapshot.
   - Move `oldAssetId` to **Immich Trash** via `DELETE /api/assets` with `{"ids": [oldAssetId], "force": false}` (never `force: true` by default).
   - Record completion in `editor_jobs.sqlite` audit table (and optionally sync `newAssetId` to `detection_checkpoint.sqlite`); clean up temp files after retention window.

**Idempotency & Crash Recovery**: Every sub-step updates SQLite (`asset_replacements` table storing `job_id`, `old_asset_id`, `new_asset_id`, `state`, `snapshot_json`, `reconcile_status`). If the server restarts mid-commit after `newAssetId` was uploaded, retrying `commit` resumes metadata reconciliation without uploading a duplicate copy or deleting the wrong asset.

---

## **3. Immich API Contracts (Verified Against Current `ImmichClient`)**

All Immich calls live exclusively in Python (`immich_static/client.py`). Before finalizing the replacement module, validate payloads against your running server's OpenAPI spec (`GET /api/openapi.json` or `/api/server/version`).

| Purpose | Method & Endpoint | Status in `immich_static/client.py` |
| --- | --- | --- |
| Get full asset details (`exifInfo`, `tags`, `checksum`, `updatedAt`) | `GET /api/assets/{id}` | Exists (`get_asset_info`) |
| Get all albums containing an asset | `GET /api/albums?assetId={id}` | **Add** (`get_asset_albums`) |
| Download original video (mount fallback) | `GET /api/assets/{id}/original` | Exists (`download_asset`) |
| Upload edited MP4 | `POST /api/assets` | Exists (`upload_asset` — extend to support arbitrary `deviceAssetId` & video MIME/streaming without reading huge files fully into RAM) |
| Update asset metadata (`dateTimeOriginal`, `description`, `isFavorite`, `latitude`, `longitude`, `visibility`) | `PUT /api/assets/{id}` / `PUT /api/assets` | **Add** (`update_asset`) |
| Copy asset info (albums, tags, etc.) | `PUT /api/assets/copy` | **Add** (`copy_asset_info`) |
| Add asset to albums | `PUT /api/albums/{albumId}/assets` | Exists (`add_assets_to_album`) |
| Tag asset | `PUT /api/tags/{tagId}/assets` | Exists (`tag_assets`) |
| Trash original asset (`force: false`) | `DELETE /api/assets` | **Add** (`delete_assets(..., force=False)`) |

> **Important upload note**: The current `ImmichClient.upload_asset()` reads the entire file into memory (`f.read()`). For multi-GB videos, replace this with streaming multipart upload (e.g., `http.client` chunked streaming or `requests`/`httpx` streaming if added as a dependency) so memory usage stays flat.

---

## **4. Backend API Endpoints (`immich_static/editor_server.py`)**

Dedicated HTTP server (`ThreadingHTTPServer` in `immich_static/editor_server.py`, default port `9002`) with token auth (`X-Webhook-Secret` / `Bearer`) and CORS headers (`Access-Control-Allow-Methods: GET, POST, DELETE, OPTIONS`):

| Method | Endpoint | Purpose |
| --- | --- | --- |
| `GET` | `/api/editor/assets/{id}` | Probe video via local mount (or fallback) + Immich metadata: normalized width/height, rotation, fps, duration, codecs, albums, tags, timestamps, mount status. |
| `POST` | `/api/editor/jobs` | Validate edit spec (`rotation`, `trim`, `crop`, `preset`, `preserveMetadata`), snapshot Immich metadata, enqueue job, return `{ jobId, status }`. |
| `GET` | `/api/editor/jobs/{jobId}` | Return current state, `progress` (`0–100`), stage message, `newAssetId`, and metadata reconciliation report. |
| `GET` | `/api/editor/jobs/{jobId}/preview` | Stream processed MP4 (`Range` / `video/mp4`) so the user can review before committing replacement. |
| `POST` | `/api/editor/jobs/{jobId}/cancel` | Terminate active `ffmpeg` subprocess and mark job cancelled. |
| `POST` | `/api/editor/jobs/{jobId}/commit` | Idempotently upload, verify, reconcile all metadata/albums/tags, and trash original. |
| `DELETE` | `/api/editor/jobs/{jobId}` | Discard temporary job files (if not committed). |

### **Example Job Submission (`POST /api/editor/jobs`)**
```json
{
  "assetId": "immich-asset-uuid",
  "operations": {
    "rotation": 90,
    "trim": { "start": 5.0, "end": 30.0 },
    "crop": { "x": 120, "y": 0, "width": 1680, "height": 1080 }
  },
  "output": {
    "format": "mp4",
    "quality": "balanced"
  }
}
```
Crop coordinates are submitted in **post-rotation display pixel space** (matching what the user sees in the browser video preview) and validated server-side against the normalized rotated dimensions.

---

## **5. Video Processing & Orientation Pipeline (`immich_static/editor.py`)**

### **Handling Rotation & Crop Accurately**
Browser `<video>` players automatically apply container rotation metadata (`displaymatrix` / `rotate` tag) when displaying video frames. FFmpeg's filter pipeline must match this **exact** visual orientation:

1. **Probe (`ffprobe`)**: Extract `width`, `height`, `r_frame_rate`, `duration`, `pix_fmt`, audio presence, container/stream `tags`, and rotation from `stream_side_data` (`Display Matrix` `rotation`) or `tags.rotate`.
2. **Normalize orientation first**: Let `ffmpeg` auto-rotate input frames to upright display orientation (default `ffmpeg` behavior, while stripping the output `rotate` tag via `-metadata:s:v:0 rotate=0` so players don't double-rotate).
3. **Apply user transforms in predictable order**:
   - **Step 1 — User Rotation** (`90°` → `transpose=1`, `180°` → `transpose=1,transpose=1` or `hflip,vflip`, `270°` → `transpose=2`).
   - **Step 2 — Crop** (`crop=w:h:x:y`, with `w` and `h` clamped within post-rotation bounds and snapped down/adjusted to even integers for `yuv420p` / `libx264`).
   - **Step 3 — Trim** (`-ss <start>` before `-i` for fast keyframe seek + `-t <duration>` or `-ss`/`-to` accuracy, ensuring audio stays in sync).
4. **Encode**:
   - Video: `libx264`, `-pix_fmt yuv420p`, `-movflags +faststart`, preset `medium`, CRF (`18` High / `20` Balanced / `24` Compact).
   - Audio: `-c:a aac -b:a 192k` if audio stream exists (`has_audio`), otherwise `-an`.
   - Progress: `-progress pipe:1 -nostats` parsed line-by-line (`out_time_us`) to update job progress `%` in SQLite.
5. **Metadata Injection**:
   - Pass `-map_metadata 0` (excluding `rotate` on video stream).
   - If `exiftool` is installed on the host, copy non-geometric metadata tags from the original file to `processed.mp4` (`-TagsFromFile <orig> -All:All -ImageWidth= -ImageHeight= -Rotation= -Orientation= -Duration=`) and re-apply `CreateDate` / `Keys:CreationDate` / GPS if needed.
6. **Security & Shutdown**: Always invoke `ffmpeg`, `ffprobe`, and `exiftool` via `subprocess.Popen([...])` / `subprocess.run([...])` argument lists (`shell=False`). Never accept filesystem paths from HTTP requests; resolve jobs strictly from internal UUIDs under `EDITOR_WORK_DIR`. Cap CPU usage via `-threads` (`EDITOR_FFMPEG_THREADS`), and on `SIGINT`/`SIGTERM`, terminate active FFmpeg subprocesses cleanly and mark interrupted jobs as recoverable rather than blocking shutdown.

---

## **6. Browser Extension Design (`extension/`)**

Fits cleanly into the existing unpacked extension structure without introducing a bundler:

```text
extension/
├── manifest.json                   # Register new content script/CSS modules
├── background/
│   └── service-worker.js           # Extend PROXY_FETCH origin allowlist for editorBackendUrl + CHECK_HEALTH status
├── shared/
│   ├── backend-api.js              # Existing static/extract daemon client (ports/URL unchanged)
│   ├── editor-api.js               # NEW: Video Editor server client (probeAsset, createEditJob, getEditJob, commitEditJob, cancelEditJob)
│   └── immich-api.js
├── content/
│   ├── content.js                  # Add "Edit Video" button in #ist-top-actions; launch editor modal
│   ├── shortcuts.js                # Pause global viewer hotkeys while editor modal is open
│   ├── video-editor.js             # NEW: Shadow DOM editor controller (video preview, canvas crop, trim timeline, job polling, commit modal)
│   ├── video-editor.css            # NEW: Scoped CSS injected inside ShadowRoot (isolated from Immich UI)
│   ├── toast.js
│   └── content.css
├── options/                        # Add Editor Server URL (default http://localhost:9002), Editor Secret, & default quality preset
└── popup/                          # Show health badge for both Static Daemon and Editor Server
```

### **Extension UX Highlights**
- **Top Bar Integration**: Adds a scissors/edit icon button inside `#ist-top-actions` right next to the existing Extract Frame and Smart Sharp buttons.
- **Shadow DOM Isolation**: Editor overlay attaches to `document.body` via `attachShadow({ mode: "open" })` so Immich's styles never leak into the editor and vice versa.
- **Real-Time Client Preview**:
  - Rotation (`0°`, `90°`, `180°`, `270°`) and crop rectangle preview live over the `<video>` element at 60fps without server round-trips.
  - Trim handles let the user scrub and loop the `[start, end]` segment, with fine step buttons (`-1 frame` / `+1 frame`).
- **Pre-Commit Verification**: After FFmpeg finishes on the backend, the user can toggle **Preview Edited Result** (streaming from `/api/editor/jobs/{jobId}/preview`) and inspect the summary (*Albums preserved: N • Tags preserved: M • Original timestamp kept • Original moved to Immich Trash*) before clicking **Save & Replace**.
- **Post-Commit Navigation**: Once committed, the extension closes the overlay, shows a success toast, and optionally navigates directly to `/photos/{newAssetId}` so the user lands cleanly on the replaced video instead of a trashed asset.

---

## **7. Backend Module Layout (`immich_static/`)**

```text
immich_static/
├── cli.py                # Existing CLI; add `immich-static editor-serve` & `immich-static edit` (leave `serve` untouched)
├── client.py             # Extend ImmichClient: get_asset_albums, update_asset, copy_asset_info, delete_assets, streaming upload_asset
├── core.py               # Reuse resolve_local_video_path, Checkpoint; extend get_video_metadata() for rotation/audio/codecs
├── exif.py               # Reuse timestamp/GPS parsing; add video container metadata preservation helper (ffmpeg + exiftool)
├── editor.py             # NEW: FFmpeg filter builder, progress runner, ffprobe validator, replacement state machine & recovery
├── editor_server.py      # NEW: Standalone HTTP server (`immich-static editor-serve`) with /api/editor/* routes & single-worker queue
├── server.py             # Existing static/extract webhook server (UNCHANGED)
├── sync.py               # Existing album/tag sync helpers
└── ...
```

### **Configuration (`.env`)**
Reuses existing `IMMICH_API_URL`, `IMMICH_API_KEY`, `IMMICH_LIBRARY_PATH`, `IMMICH_REMOTE_PATH_PREFIX`, `IMMICH_LOCAL_PATH_PREFIX`, and `WEBHOOK_SECRET`, with isolated editor settings:

```bash
EDITOR_HOST=0.0.0.0
EDITOR_PORT=9002                  # Separate port from static webhook server (8080/9001)
EDITOR_SECRET=                    # Optional separate auth token (falls back to WEBHOOK_SECRET)
EDITOR_IMMICH_API_KEY=            # Optional dedicated API key with delete permission (falls back to IMMICH_API_KEY)
EDITOR_DB_PATH=./editor_jobs.sqlite
EDITOR_WORK_DIR=./editor_jobs     # Temporary job files (auto-cleaned after commit/cancel)
EDITOR_FFMPEG_THREADS=4           # Cap FFmpeg CPU threads so static detection stays responsive
EDITOR_MAX_UPLOAD_GB=10           # Safety limit on input video size
EDITOR_DEFAULT_QUALITY=balanced   # high | balanced | compact
EDITOR_TRASH_ORIGINAL=true        # Move original to Immich Trash (false = keep both)
```

---

## **8. Implementation Roadmap**

1. **Milestone 1 — `ImmichClient` & Metadata Snapshot/Restore (`client.py`, `exif.py`)**
   - Validate Immich v3+ endpoints against `/api/openapi.json` on your server.
   - Implement streaming `upload_asset()`, `get_asset_albums()`, `update_asset()`, `copy_asset_info()`, `delete_assets(..., force=False)`.
   - Build snapshot + full reconciliation + verification assertions (albums, tags, timestamps, GPS, description, favorite, visibility).
2. **Milestone 2 — FFmpeg Processing & Metadata Preservation (`editor.py`, `core.py`)**
   - Extend `get_video_metadata()` to read display matrix rotation, streams, codecs, and container tags.
   - Build safe `ffmpeg` argument builder (autorotate handling, user rotation, even-aligned crop, trim, `-progress pipe:1`, `ffprobe` validation).
   - Implement MP4/QuickTime metadata + `exiftool` copy pass so downloaded files keep original dates and GPS.
   - Expose via `immich-static edit` CLI command for fast headless testing on one real video first.
3. **Milestone 3 — Separate Server, SQLite Job Queue & Crash Recovery (`editor_server.py`, `cli.py`)**
   - Add `video_edit_jobs` and `asset_replacements` tables in `EDITOR_DB_PATH` (`editor_jobs.sqlite`, SQLite WAL).
   - Build standalone `immich-static editor-serve` daemon (`editor_server.py`) with dedicated single-worker edit thread, `/api/editor/*` endpoints (`Range` streaming for `/preview`), and clean `SIGINT` subprocess termination.
   - Implement startup recovery check for any jobs interrupted mid-commit, plus optional `systemd` unit support (`immich-static-editor.service`).
4. **Milestone 4 — Extension Editor Overlay (`extension/`)**
   - Add `editorBackendUrl` / `editorBackendSecret` settings to `options/`, `service-worker.js` (`PROXY_FETCH` + health check), and `popup/`.
   - Add `EditorApi` (`extension/shared/editor-api.js`) and `ShortcutsManager` modal-lock handling.
   - Build Shadow DOM `video-editor.js` + `video-editor.css` (rotation buttons, interactive `<canvas>` crop box with aspect presets, dual-handle trim bar, before/after preview, Save & Replace confirmation).
   - Wire "Edit Video" button in `content.js` and auto-navigation to `newAssetId` on commit.
5. **Milestone 5 — Hardening & Edge Cases**
   - Test portrait/landscape phone videos with `90°`/`-90°`/`180°` display matrices.
   - Test videos with no audio track, HDR/10-bit inputs, multi-GB files, and local mount vs API download fallback.
   - Test interrupting `immich-static editor-serve` mid-encode and mid-commit to verify journal recovery, zero data loss, and zero impact on the running `immich-static.service` daemon.

---

## **9. Recommended First Acceptance Test**

Before building the extension UI, test Milestone 1 + 2 end-to-end via CLI/API on **one test video** that has:
- Non-zero rotation metadata (e.g., portrait phone video)
- Multiple Immich albums + at least one tag + GPS coordinates + description + favorite flag

Verify that after running rotate + trim + crop + commit:
1. `newAssetId` plays properly in Immich Web & Mobile with correct orientation and duration.
2. `newAssetId` appears in the **exact same timeline date**, **all original albums**, **all original tags**, and retains **GPS, description, and favorite status**.
3. Downloading `newAssetId` produces an MP4 whose internal `CreateDate` and GPS tags match the original.
4. `oldAssetId` is safely sitting in **Immich Trash** (recoverable if anything looks off).
