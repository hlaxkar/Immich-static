"""
immich_static.editor — Video editing engine, SQLite job/replacement journal,
FFmpeg transform pipeline, and full-fidelity Immich metadata reconciliation.
"""

import json
import os
import queue
import shutil
import sqlite3
import subprocess
import threading
import time
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Set, Tuple

from immich_static.client import ImmichClient
from immich_static.core import VIDEO_EXTENSIONS, resolve_local_video_path
from immich_static.exif import (
    VideoMetadata,
    copy_video_container_metadata,
    parse_iso_datetime,
    probe_video,
)

QUALITY_PRESETS: Dict[str, int] = {
    "high": 18,
    "balanced": 20,
    "compact": 24,
}

LOSSLESS_MP4_CONTAINERS = frozenset({".mp4", ".mov", ".m4v"})
LOSSLESS_MP4_VIDEO_CODECS = frozenset({"h264", "hevc", "h265", "mpeg4", "av1"})

_ZSCALE_TONEMAP_AVAILABLE: Optional[bool] = None


def _has_zscale_tonemap() -> bool:
    global _ZSCALE_TONEMAP_AVAILABLE
    if _ZSCALE_TONEMAP_AVAILABLE is not None:
        return _ZSCALE_TONEMAP_AVAILABLE
    try:
        res = subprocess.run(["ffmpeg", "-hide_banner", "-filters"], capture_output=True, text=True, timeout=5, check=False)
        out = res.stdout or ""
        _ZSCALE_TONEMAP_AVAILABLE = ("zscale" in out and "tonemap" in out)
    except Exception:
        _ZSCALE_TONEMAP_AVAILABLE = False
    return _ZSCALE_TONEMAP_AVAILABLE

DEFAULT_EDITOR_DB_PATH = "./editor_jobs.sqlite"
DEFAULT_EDITOR_WORK_DIR = "./editor_jobs"

ACTIVE_JOB_STATUSES = (
    "queued",
    "snapshotting",
    "resolving",
    "downloading",
    "processing",
    "tagging_file",
    "validating",
)


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def resolve_editor_asset_path(
    asset_info: Dict[str, Any],
    folder: Optional[Path] = None,
    remote_prefix: Optional[str] = None,
    local_prefix: Optional[str] = None,
) -> Optional[Path]:
    """
    Resolves the physical filesystem path for an Immich asset on the local machine
    without importing server.py (keeps editor process decoupled from webhook server).
    """
    orig_path_str = asset_info.get("originalPath") or ""
    orig_name = asset_info.get("originalFileName") or (Path(orig_path_str).name if orig_path_str else "")

    if orig_path_str and remote_prefix and local_prefix:
        norm_orig = os.path.normpath(orig_path_str)
        norm_remote = os.path.normpath(remote_prefix)
        remote_boundary = norm_remote if norm_remote == os.sep else norm_remote.rstrip(os.sep) + os.sep
        if norm_orig == norm_remote or norm_orig.startswith(remote_boundary):
            rel = os.path.relpath(norm_orig, norm_remote)
            candidate = Path(local_prefix) / rel
            if candidate.is_file():
                return candidate.resolve()

    if orig_path_str:
        candidate = Path(orig_path_str)
        if candidate.is_file():
            return candidate.resolve()

    if folder and folder.is_dir() and orig_path_str:
        resolved = resolve_local_video_path(orig_path_str, folder)
        if resolved and resolved.is_file():
            return resolved.resolve()

        candidate = folder / orig_path_str.lstrip("/")
        if candidate.is_file():
            return candidate.resolve()

        parts = Path(orig_path_str).parts
        for i in range(len(parts)):
            sub_candidate = folder / Path(*parts[i:])
            if sub_candidate.is_file():
                return sub_candidate.resolve()

    if folder and folder.is_dir() and orig_name:
        direct_name_match = folder / orig_name
        if direct_name_match.is_file():
            return direct_name_match.resolve()

    return None


def _snap_even(value: int, minimum: int = 2) -> int:
    snapped = value - (value % 2)
    return max(minimum, snapped)


def normalize_edit_operations(
    operations: Optional[Dict[str, Any]],
    display_width: int,
    display_height: int,
    duration_s: float,
) -> Dict[str, Any]:
    """
    Validates and normalizes user editing operations (rotation, trim, crop)
    in post-rotation display pixel space.
    """
    ops = operations or {}

    # 1. Rotation: 0, 90, 180, 270
    try:
        rotation = int(ops.get("rotation", 0)) % 360
    except (TypeError, ValueError):
        raise ValueError("Invalid rotation value; expected 0, 90, 180, or 270.")
    if rotation not in (0, 90, 180, 270):
        raise ValueError(f"Unsupported rotation {rotation}°; allowed values are 0, 90, 180, 270.")

    post_w = display_height if rotation in (90, 270) else display_width
    post_h = display_width if rotation in (90, 270) else display_height
    if post_w <= 0 or post_h <= 0:
        raise ValueError("Cannot normalize edit operations: video dimensions are unknown (0x0).")

    # 2. Trim
    trim_raw = ops.get("trim")
    trim_norm: Optional[Dict[str, float]] = None
    if trim_raw is not None:
        if not isinstance(trim_raw, dict):
            raise ValueError("'trim' must be an object with 'start' and 'end'.")
        try:
            start = float(trim_raw.get("start", 0.0))
            end = float(trim_raw.get("end", duration_s))
        except (TypeError, ValueError):
            raise ValueError("'trim.start' and 'trim.end' must be numbers.")

        if start < 0:
            start = 0.0
        if duration_s > 0:
            end = min(end, duration_s)
        if end - start < 0.1:
            raise ValueError("Trim duration must be at least 0.1 seconds.")
        if start > 0.01 or (duration_s > 0 and end < duration_s - 0.05):
            trim_norm = {"start": round(start, 3), "end": round(end, 3)}

    # 3. Crop (in post-rotation display coordinates)
    crop_raw = ops.get("crop")
    crop_norm: Optional[Dict[str, int]] = None
    if crop_raw is not None:
        if not isinstance(crop_raw, dict):
            raise ValueError("'crop' must be an object with x, y, width, height.")
        try:
            cx = int(round(float(crop_raw.get("x", 0))))
            cy = int(round(float(crop_raw.get("y", 0))))
            cw = int(round(float(crop_raw.get("width", post_w))))
            ch = int(round(float(crop_raw.get("height", post_h))))
        except (TypeError, ValueError):
            raise ValueError("Crop x, y, width, height must be numeric.")

        cx = max(0, min(cx, post_w - 2))
        cy = max(0, min(cy, post_h - 2))
        cw = min(cw, post_w - cx)
        ch = min(ch, post_h - cy)
        cw = _snap_even(cw, minimum=2)
        ch = _snap_even(ch, minimum=2)

        if cx > 0 or cy > 0 or cw < _snap_even(post_w) or ch < _snap_even(post_h):
            crop_norm = {"x": cx, "y": cy, "width": cw, "height": ch}

    remove_audio = bool(ops.get("removeAudio", False))

    if rotation == 0 and trim_norm is None and crop_norm is None and not remove_audio:
        raise ValueError("No editing operations selected (rotation, trim, crop, or removeAudio required).")

    return {
        "rotation": rotation,
        "trim": trim_norm,
        "crop": crop_norm,
        "removeAudio": remove_audio,
        "postRotationWidth": post_w,
        "postRotationHeight": post_h,
    }


def normalize_output_options(output: Optional[Dict[str, Any]], default_quality: str = "balanced") -> Dict[str, Any]:
    out = output or {}
    fmt = str(out.get("format", "mp4")).lower()
    if fmt != "mp4":
        raise ValueError(f"Unsupported output format '{fmt}'. Only 'mp4' is supported.")
    quality = str(out.get("quality", default_quality)).lower()
    if quality not in QUALITY_PRESETS:
        quality = default_quality if default_quality in QUALITY_PRESETS else "balanced"
    lossless = bool(out.get("lossless", True))
    return {
        "format": "mp4",
        "quality": quality,
        "crf": QUALITY_PRESETS[quality],
        "lossless": lossless,
    }


def can_use_lossless_copy(
    operations: Dict[str, Any],
    output_opts: Dict[str, Any],
    source_path: Path,
    video_codec: str = "",
) -> bool:
    """
    Lossless stream copy (-c:v copy) is possible whenever no pixel crop is requested,
    lossless mode is enabled, and the source container/codec fits MP4 stream copying.
    Supports orientation-only, trim-only, orientation+trim, and audio removal.
    """
    if operations.get("crop") is not None:
        return False
    if not output_opts.get("lossless", True):
        return False
    ext_ok = source_path.suffix.lower() in LOSSLESS_MP4_CONTAINERS
    codec_ok = (video_codec or "").lower() in LOSSLESS_MP4_VIDEO_CODECS
    return ext_ok and codec_ok


def build_ffmpeg_command(
    source_path: Path,
    output_path: Path,
    operations: Dict[str, Any],
    output_opts: Dict[str, Any],
    has_audio: bool = True,
    ffmpeg_threads: int = 4,
    meta_hints: Optional[VideoMetadata] = None,
    input_rotation: int = 0,
    lossless: bool = False,
    is_hdr: bool = False,
) -> List[str]:
    """
    Constructs a safe FFmpeg argument list (no shell interpolation).
    When lossless=True and no crop is requested, uses stream copy (-c:v copy) with
    -display_rotation for orientation and -ss/-t for trim, avoiding re-encoding.
    """
    cmd: List[str] = ["ffmpeg", "-y", "-hide_banner", "-loglevel", "error"]

    rotation = int(operations.get("rotation", 0))
    crop = operations.get("crop")
    remove_audio = bool(operations.get("removeAudio", False))
    use_lossless = bool(lossless and crop is None)

    if use_lossless and rotation != 0:
        total_cw = (int(input_rotation) + rotation) % 360
        ccw_map = {0: "0", 90: "-90", 180: "-180", 270: "90"}
        cmd.extend(["-display_rotation:v:0", ccw_map[total_cw]])

    trim = operations.get("trim")
    if trim:
        start = float(trim["start"])
        if start > 0:
            cmd.extend(["-ss", f"{start:.3f}"])

    cmd.extend(["-i", str(source_path)])

    if trim:
        duration = float(trim["end"]) - float(trim["start"])
        cmd.extend(["-t", f"{duration:.3f}"])

    if use_lossless:
        cmd.extend(["-c:v", "copy"])
        if remove_audio or not has_audio:
            cmd.append("-an")
        else:
            cmd.extend(["-c:a", "copy"])
        if trim:
            cmd.extend(["-avoid_negative_ts", "make_zero"])
        cmd.extend(["-map_metadata", "0"])
    else:
        filters: List[str] = []
        if rotation == 90:
            filters.append("transpose=1")
        elif rotation == 180:
            filters.append("hflip,vflip")
        elif rotation == 270:
            filters.append("transpose=2")

        if crop:
            filters.append(f"crop={int(crop['width'])}:{int(crop['height'])}:{int(crop['x'])}:{int(crop['y'])}")
        else:
            filters.append("scale=trunc(iw/2)*2:trunc(ih/2)*2")

        if is_hdr and _has_zscale_tonemap():
            filters.append(
                "zscale=t=linear:npl=100,format=gbrpf32le,zscale=p=bt709,"
                "tonemap=tonemap=hable:desat=0,zscale=t=bt709:m=bt709:r=tv,format=yuv420p"
            )

        if filters:
            cmd.extend(["-vf", ",".join(filters)])

        crf = int(output_opts.get("crf", QUALITY_PRESETS["balanced"]))
        cmd.extend([
            "-c:v", "libx264",
            "-preset", "medium",
            "-crf", str(crf),
            "-pix_fmt", "yuv420p",
        ])
        if ffmpeg_threads > 0:
            cmd.extend(["-threads", str(int(ffmpeg_threads))])

        if has_audio and not remove_audio:
            cmd.extend(["-c:a", "aac", "-b:a", "192k"])
        else:
            cmd.append("-an")

        # Preserve container tags while resetting display rotation since rotation is baked into pixels
        cmd.extend(["-map_metadata", "0", "-metadata:s:v:0", "rotate=0"])

    if meta_hints:
        if meta_hints.creation_time:
            _, _, dt = parse_iso_datetime(meta_hints.creation_time)
            if dt:
                cmd.extend(["-metadata", f"creation_time={dt.astimezone(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')}"])
        if meta_hints.latitude is not None and meta_hints.longitude is not None:
            alt_str = f"{meta_hints.altitude:+.3f}" if meta_hints.altitude is not None else ""
            iso_loc = f"{meta_hints.latitude:+.6f}{meta_hints.longitude:+.6f}{alt_str}/"
            cmd.extend(["-metadata", f"location={iso_loc}"])
        if meta_hints.make:
            cmd.extend(["-metadata", f"make={meta_hints.make}"])
        if meta_hints.model:
            cmd.extend(["-metadata", f"model={meta_hints.model}"])

    cmd.extend(["-movflags", "+faststart", "-progress", "pipe:1", "-nostats", str(output_path)])
    return cmd


def validate_processed_video(
    output_path: Path,
    expected_operations: Dict[str, Any],
    lossless: bool = False,
) -> Dict[str, Any]:
    """Validates processed MP4 file via ffprobe before allowing replacement."""
    if not output_path.is_file() or output_path.stat().st_size < 512:
        raise RuntimeError("Processed video file is missing or empty.")

    meta = probe_video(output_path, timeout=20)
    if meta.width <= 0 or meta.height <= 0:
        raise RuntimeError("Processed video has invalid dimensions (0x0).")
    if meta.duration_s <= 0:
        raise RuntimeError("Processed video has invalid duration (<= 0s).")

    crop = expected_operations.get("crop")
    if crop:
        if abs(meta.display_width - int(crop["width"])) > 2 or abs(meta.display_height - int(crop["height"])) > 2:
            raise RuntimeError(
                f"Output dimensions {meta.display_width}x{meta.display_height} do not match "
                f"expected crop {crop['width']}x{crop['height']}."
            )

    if expected_operations.get("removeAudio") and meta.has_audio:
        raise RuntimeError("Audio track is still present even though removeAudio was requested.")

    return {
        "width": meta.display_width,
        "height": meta.display_height,
        "duration": round(meta.duration_s, 3),
        "fps": round(meta.fps, 2),
        "codec": meta.codec,
        "hasAudio": meta.has_audio,
        "audioRemoved": bool(expected_operations.get("removeAudio", False)),
        "lossless": bool(lossless),
        "rotation": meta.rotation,
        "size": output_path.stat().st_size,
    }


def capture_asset_snapshot(
    client: ImmichClient,
    asset_id: str,
    local_meta: Optional[VideoMetadata] = None,
) -> Dict[str, Any]:
    """
    Captures a complete pre-edit metadata snapshot of an Immich asset:
    albums, tags, timestamps, timezone, GPS, camera EXIF, description, favorite, visibility, stacks.
    """
    asset_info = client.get_asset_info(asset_id)
    if not asset_info or not isinstance(asset_info, dict) or not asset_info.get("id"):
        raise RuntimeError(f"Asset '{asset_id}' not found in Immich.")

    asset_type = str(asset_info.get("type") or "").upper()
    if asset_type and asset_type not in ("VIDEO", "LIVE_PHOTO_VIDEO"):
        raise ValueError(f"Asset '{asset_id}' is type '{asset_type}', not a video.")

    albums_raw = client.get_asset_albums(asset_id)
    albums = [
        {"id": str(a["id"]), "albumName": a.get("albumName") or ""}
        for a in albums_raw
        if isinstance(a, dict) and a.get("id")
    ]

    tags_raw = asset_info.get("tags") or []
    tags = [
        {"id": str(t["id"]), "name": t.get("name") or t.get("value") or ""}
        for t in tags_raw
        if isinstance(t, dict) and t.get("id")
    ]

    exif = asset_info.get("exifInfo") or {}
    if not isinstance(exif, dict):
        exif = {}

    date_original = (
        exif.get("dateTimeOriginal")
        or asset_info.get("fileCreatedAt")
        or asset_info.get("localDateTime")
        or (local_meta.creation_time if local_meta else None)
    )

    latitude = exif.get("latitude")
    longitude = exif.get("longitude")
    altitude = exif.get("altitude")
    if latitude is None and local_meta and local_meta.latitude is not None:
        latitude = local_meta.latitude
        longitude = local_meta.longitude
        altitude = local_meta.altitude

    stack_obj = asset_info.get("stack") if isinstance(asset_info.get("stack"), dict) else None

    return {
        "assetId": str(asset_info["id"]),
        "originalFileName": asset_info.get("originalFileName") or f"{asset_id}.mp4",
        "originalPath": asset_info.get("originalPath") or "",
        "ownerId": asset_info.get("ownerId"),
        "checksum": asset_info.get("checksum"),
        "updatedAt": asset_info.get("updatedAt"),
        "fileCreatedAt": asset_info.get("fileCreatedAt"),
        "fileModifiedAt": asset_info.get("fileModifiedAt"),
        "localDateTime": asset_info.get("localDateTime"),
        "dateTimeOriginal": date_original,
        "timeZone": exif.get("timeZone"),
        "latitude": latitude,
        "longitude": longitude,
        "altitude": altitude,
        "description": exif.get("description") if exif.get("description") is not None else asset_info.get("description"),
        "make": exif.get("make") or (local_meta.make if local_meta else None),
        "model": exif.get("model") or (local_meta.model if local_meta else None),
        "lensModel": exif.get("lensModel"),
        "isFavorite": bool(asset_info.get("isFavorite", False)),
        "isArchived": bool(asset_info.get("isArchived", False)),
        "visibility": asset_info.get("visibility"),
        "rating": exif.get("rating") if exif.get("rating") is not None else asset_info.get("rating"),
        "livePhotoVideoId": asset_info.get("livePhotoVideoId"),
        "stackId": (stack_obj.get("id") if stack_obj else None) or asset_info.get("stackParentId"),
        "albums": albums,
        "tags": tags,
        "capturedAt": _utc_now_iso(),
    }


def _build_edited_filename(original_name: str) -> str:
    p = Path(original_name or "video.mp4")
    stem = p.stem or "video"
    if not stem.endswith("_edited"):
        stem = f"{stem}_edited"
    return f"{stem}.mp4"


def _format_immich_duration(duration_s: float) -> Optional[str]:
    """Formats duration as integer milliseconds string for Immich v3+ upload API."""
    if duration_s <= 0:
        return None
    return str(int(round(duration_s * 1000)))


def _apply_immich_asset_fields(client: ImmichClient, new_asset_id: str, snapshot: Dict[str, Any]) -> Dict[str, Any]:
    """Applies mutable Immich asset fields with graceful fallback for version differences."""
    candidate_fields: Dict[str, Any] = {}
    if snapshot.get("dateTimeOriginal"):
        candidate_fields["dateTimeOriginal"] = snapshot["dateTimeOriginal"]
    if snapshot.get("timeZone"):
        candidate_fields["timeZone"] = snapshot["timeZone"]
    if snapshot.get("description") is not None and snapshot.get("description") != "":
        candidate_fields["description"] = snapshot["description"]
    if snapshot.get("isFavorite") is not None:
        candidate_fields["isFavorite"] = bool(snapshot["isFavorite"])
    if snapshot.get("visibility"):
        candidate_fields["visibility"] = snapshot["visibility"]
    elif snapshot.get("isArchived") is not None:
        candidate_fields["isArchived"] = bool(snapshot["isArchived"])
    if snapshot.get("latitude") is not None and snapshot.get("longitude") is not None:
        candidate_fields["latitude"] = float(snapshot["latitude"])
        candidate_fields["longitude"] = float(snapshot["longitude"])
    if snapshot.get("rating") is not None:
        candidate_fields["rating"] = snapshot["rating"]

    if not candidate_fields:
        return {"applied": [], "skipped": []}

    try:
        client.update_asset(new_asset_id, candidate_fields)
        return {"applied": list(candidate_fields.keys()), "skipped": []}
    except Exception:
        # Retry field-by-field so one unsupported field (e.g. rating, timeZone, or visibility on older Immich)
        # never blocks timestamps, GPS, description, or favorite status.
        applied: List[str] = []
        skipped: List[str] = []
        # Apply lat/lon together if both exist
        lat = candidate_fields.pop("latitude", None)
        lon = candidate_fields.pop("longitude", None)
        if lat is not None and lon is not None:
            try:
                client.update_asset(new_asset_id, {"latitude": lat, "longitude": lon})
                applied.extend(["latitude", "longitude"])
            except Exception:
                skipped.extend(["latitude", "longitude"])

        for k, v in candidate_fields.items():
            try:
                client.update_asset(new_asset_id, {k: v})
                applied.append(k)
            except Exception:
                skipped.append(k)
        return {"applied": applied, "skipped": skipped}


def reconcile_and_verify_metadata(
    client: ImmichClient,
    old_asset_id: str,
    new_asset_id: str,
    snapshot: Dict[str, Any],
) -> Dict[str, Any]:
    """
    Transfers albums, tags, timestamps, GPS, description, favorite, and visibility
    from old_asset_id to new_asset_id, then verifies the result on Immich before
    the original asset may be trashed.
    """
    report: Dict[str, Any] = {
        "copyEndpointUsed": False,
        "albumsExpected": len(snapshot.get("albums") or []),
        "albumsRestored": 0,
        "missingAlbums": [],
        "tagsExpected": len(snapshot.get("tags") or []),
        "tagsRestored": 0,
        "missingTags": [],
        "fieldsUpdate": {},
        "mismatchedFields": [],
        "verified": False,
        "warnings": [],
    }

    # 1. Best-effort Immich /api/assets/copy
    try:
        client.copy_asset_info(
            source_id=old_asset_id,
            target_id=new_asset_id,
            albums=True,
            favorite=True,
            shared_links=False,
            sidecar=True,
            stack=True,
            tags=True,
        )
        report["copyEndpointUsed"] = True
    except Exception as e:
        report["warnings"].append(f"copy_asset_info fallback: {e}")

    # 2. Explicit album reconciliation
    expected_album_ids = [str(a["id"]) for a in (snapshot.get("albums") or []) if a.get("id")]
    for aid in expected_album_ids:
        try:
            client.add_assets_to_album(aid, [new_asset_id])
        except Exception as e:
            report["warnings"].append(f"add_assets_to_album({aid}) error: {e}")

    # 3. Explicit tag reconciliation
    expected_tag_ids = [str(t["id"]) for t in (snapshot.get("tags") or []) if t.get("id")]
    for tid in expected_tag_ids:
        try:
            client.tag_assets(tid, [new_asset_id])
        except Exception as e:
            report["warnings"].append(f"tag_assets({tid}) error: {e}")

    # 4. Explicit mutable fields update (timestamps, GPS, description, favorite, visibility)
    fields_update = _apply_immich_asset_fields(client, new_asset_id, snapshot)
    report["fieldsUpdate"] = fields_update

    # 5. Verification pass against Immich API
    new_info = client.get_asset_info(new_asset_id)
    if not new_info or not new_info.get("id"):
        raise RuntimeError(f"Replacement asset '{new_asset_id}' could not be retrieved for verification.")

    actual_albums = client.get_asset_albums(new_asset_id)
    actual_album_ids: Set[str] = {str(a["id"]) for a in actual_albums if isinstance(a, dict) and a.get("id")}
    missing_albums = [aid for aid in expected_album_ids if aid not in actual_album_ids]
    report["albumsRestored"] = len(expected_album_ids) - len(missing_albums)
    report["missingAlbums"] = missing_albums

    actual_tags_raw = new_info.get("tags") or []
    actual_tag_ids: Set[str] = {str(t["id"]) for t in actual_tags_raw if isinstance(t, dict) and t.get("id")}
    missing_tags = [tid for tid in expected_tag_ids if tid not in actual_tag_ids]
    report["tagsRestored"] = len(expected_tag_ids) - len(missing_tags)
    report["missingTags"] = missing_tags

    new_exif = new_info.get("exifInfo") if isinstance(new_info.get("exifInfo"), dict) else {}
    skipped_fields = set(fields_update.get("skipped") or [])
    mismatched_fields: List[str] = []

    if snapshot.get("isFavorite") and not new_info.get("isFavorite"):
        mismatched_fields.append("isFavorite")

    if snapshot.get("description"):
        actual_desc = new_exif.get("description") if new_exif.get("description") is not None else new_info.get("description")
        if actual_desc != snapshot["description"]:
            mismatched_fields.append("description")

    expected_dt_raw = snapshot.get("dateTimeOriginal") or snapshot.get("fileCreatedAt")
    actual_dt_raw = new_exif.get("dateTimeOriginal") or new_info.get("fileCreatedAt")
    if expected_dt_raw:
        if not actual_dt_raw:
            mismatched_fields.append("dateTimeOriginal")
        else:
            _, _, dt_exp = parse_iso_datetime(str(expected_dt_raw))
            _, _, dt_act = parse_iso_datetime(str(actual_dt_raw))
            if dt_exp and dt_act:
                ts_exp = (dt_exp.replace(tzinfo=timezone.utc) if dt_exp.tzinfo is None else dt_exp).timestamp()
                ts_act = (dt_act.replace(tzinfo=timezone.utc) if dt_act.tzinfo is None else dt_act).timestamp()
                if abs(ts_exp - ts_act) > 5.0:
                    mismatched_fields.append("dateTimeOriginal")

    if snapshot.get("latitude") is not None and snapshot.get("longitude") is not None:
        if "latitude" in skipped_fields or "longitude" in skipped_fields:
            if new_exif.get("latitude") is None or new_exif.get("longitude") is None:
                mismatched_fields.append("gps")

    for optional_field in ("timeZone", "visibility", "rating"):
        if optional_field in skipped_fields:
            report["warnings"].append(f"Optional field '{optional_field}' could not be updated on Immich server.")

    report["mismatchedFields"] = mismatched_fields
    report["newAssetTimestamps"] = {
        "fileCreatedAt": new_info.get("fileCreatedAt"),
        "dateTimeOriginal": new_exif.get("dateTimeOriginal"),
        "localDateTime": new_info.get("localDateTime"),
    }

    if missing_albums or missing_tags or mismatched_fields:
        report["verified"] = False
        raise RuntimeError(
            f"Metadata verification failed before trashing original: "
            f"missingAlbums={missing_albums}, missingTags={missing_tags}, mismatchedFields={mismatched_fields}"
        )

    report["verified"] = True
    return report


class EditorStore:
    """
    Thread-safe SQLite WAL store for video edit jobs and asset replacement journals.
    Stored separately from detection_checkpoint.sqlite so editor state never risks
    checkpoint corruption or locking contention.
    """

    def __init__(self, db_path: Path):
        self.db_path = Path(db_path).resolve()
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._init_db()

    @contextmanager
    def _get_conn(self):
        conn = sqlite3.connect(str(self.db_path), check_same_thread=False, timeout=60.0)
        conn.execute("PRAGMA busy_timeout = 60000")
        conn.row_factory = sqlite3.Row
        try:
            yield conn
        finally:
            conn.close()

    def _init_db(self):
        with self._get_conn() as conn:
            conn.execute("PRAGMA journal_mode = WAL")
            conn.execute("PRAGMA synchronous = NORMAL")
            conn.execute("""
                CREATE TABLE IF NOT EXISTS editor_jobs (
                    job_id TEXT PRIMARY KEY,
                    asset_id TEXT NOT NULL,
                    status TEXT NOT NULL,
                    stage TEXT NOT NULL,
                    progress REAL DEFAULT 0.0,
                    message TEXT DEFAULT '',
                    operations_json TEXT NOT NULL,
                    output_json TEXT NOT NULL,
                    snapshot_json TEXT,
                    probe_json TEXT,
                    source_path TEXT,
                    output_path TEXT,
                    result_json TEXT,
                    reconcile_json TEXT,
                    new_asset_id TEXT,
                    error TEXT,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    completed_at TEXT
                )
            """)
            conn.execute("""
                CREATE TABLE IF NOT EXISTS asset_replacements (
                    job_id TEXT PRIMARY KEY,
                    old_asset_id TEXT NOT NULL,
                    new_asset_id TEXT,
                    state TEXT NOT NULL,
                    snapshot_json TEXT,
                    reconcile_json TEXT,
                    trashed_original INTEGER DEFAULT 0,
                    error TEXT,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                )
            """)
            conn.execute("CREATE INDEX IF NOT EXISTS idx_editor_jobs_asset ON editor_jobs(asset_id)")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_editor_jobs_status ON editor_jobs(status)")
            conn.commit()

    def create_job(
        self,
        job_id: str,
        asset_id: str,
        operations: Dict[str, Any],
        output_opts: Dict[str, Any],
        snapshot: Dict[str, Any],
        probe_info: Dict[str, Any],
    ) -> Dict[str, Any]:
        now = _utc_now_iso()
        with self._lock, self._get_conn() as conn:
            conn.execute(
                """
                INSERT INTO editor_jobs (
                    job_id, asset_id, status, stage, progress, message,
                    operations_json, output_json, snapshot_json, probe_json,
                    created_at, updated_at
                ) VALUES (?, ?, 'queued', 'queued', 0.0, 'Job queued', ?, ?, ?, ?, ?, ?)
                """,
                (
                    job_id,
                    asset_id,
                    json.dumps(operations),
                    json.dumps(output_opts),
                    json.dumps(snapshot),
                    json.dumps(probe_info),
                    now,
                    now,
                ),
            )
            conn.commit()
        return self.get_job(job_id) or {}

    ALLOWED_JOB_UPDATE_COLUMNS = frozenset({
        "status",
        "stage",
        "progress",
        "message",
        "source_path",
        "output_path",
        "new_asset_id",
        "error",
        "completed_at",
    })

    def update_job(self, job_id: str, **fields: Any) -> Optional[Dict[str, Any]]:
        if not fields:
            return self.get_job(job_id)
        json_map = {
            "operations": "operations_json",
            "output": "output_json",
            "snapshot": "snapshot_json",
            "probe": "probe_json",
            "result": "result_json",
            "reconcile": "reconcile_json",
        }
        cols: List[str] = ["updated_at = ?"]
        vals: List[Any] = [_utc_now_iso()]
        for k, v in fields.items():
            if k in json_map:
                cols.append(f"{json_map[k]} = ?")
                vals.append(json.dumps(v) if v is not None else None)
            elif k in self.ALLOWED_JOB_UPDATE_COLUMNS:
                cols.append(f"{k} = ?")
                vals.append(v)
            else:
                raise ValueError(f"Unsupported editor_jobs update column: '{k}'")
        vals.append(job_id)
        with self._lock, self._get_conn() as conn:
            conn.execute(f"UPDATE editor_jobs SET {', '.join(cols)} WHERE job_id = ?", vals)
            conn.commit()
        return self.get_job(job_id)

    def get_job(self, job_id: str) -> Optional[Dict[str, Any]]:
        with self._get_conn() as conn:
            row = conn.execute("SELECT * FROM editor_jobs WHERE job_id = ?", (job_id,)).fetchone()
            return self._row_to_dict(row) if row else None

    def list_jobs(self, limit: int = 50) -> List[Dict[str, Any]]:
        with self._get_conn() as conn:
            rows = conn.execute(
                "SELECT * FROM editor_jobs ORDER BY created_at DESC LIMIT ?",
                (limit,),
            ).fetchall()
            return [self._row_to_dict(r) for r in rows]

    def delete_job(self, job_id: str) -> bool:
        with self._lock, self._get_conn() as conn:
            cur = conn.execute("DELETE FROM editor_jobs WHERE job_id = ?", (job_id,))
            conn.commit()
            return cur.rowcount > 0

    def upsert_replacement(
        self,
        job_id: str,
        old_asset_id: str,
        state: str,
        new_asset_id: Optional[str] = None,
        snapshot: Optional[Dict[str, Any]] = None,
        reconcile: Optional[Dict[str, Any]] = None,
        trashed_original: bool = False,
        error: Optional[str] = None,
    ):
        now = _utc_now_iso()
        with self._lock, self._get_conn() as conn:
            existing = conn.execute(
                "SELECT job_id FROM asset_replacements WHERE job_id = ?",
                (job_id,),
            ).fetchone()
            if existing:
                conn.execute(
                    """
                    UPDATE asset_replacements
                    SET new_asset_id = COALESCE(?, new_asset_id),
                        state = ?,
                        reconcile_json = COALESCE(?, reconcile_json),
                        trashed_original = CASE WHEN ? = 1 THEN 1 ELSE trashed_original END,
                        error = ?,
                        updated_at = ?
                    WHERE job_id = ?
                    """,
                    (
                        new_asset_id,
                        state,
                        json.dumps(reconcile) if reconcile is not None else None,
                        1 if trashed_original else 0,
                        error,
                        now,
                        job_id,
                    ),
                )
            else:
                conn.execute(
                    """
                    INSERT INTO asset_replacements (
                        job_id, old_asset_id, new_asset_id, state, snapshot_json,
                        reconcile_json, trashed_original, error, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        job_id,
                        old_asset_id,
                        new_asset_id,
                        state,
                        json.dumps(snapshot) if snapshot is not None else None,
                        json.dumps(reconcile) if reconcile is not None else None,
                        1 if trashed_original else 0,
                        error,
                        now,
                        now,
                    ),
                )
            conn.commit()

    def get_replacement(self, job_id: str) -> Optional[Dict[str, Any]]:
        with self._get_conn() as conn:
            row = conn.execute(
                "SELECT * FROM asset_replacements WHERE job_id = ?",
                (job_id,),
            ).fetchone()
            if not row:
                return None
            d = dict(row)
            d["snapshot"] = json.loads(d.pop("snapshot_json")) if d.get("snapshot_json") else None
            d["reconcile"] = json.loads(d.pop("reconcile_json")) if d.get("reconcile_json") else None
            d["trashedOriginal"] = bool(d.pop("trashed_original", 0))
            return d

    def recover_interrupted_jobs(self) -> int:
        """
        Marks in-flight jobs interrupted by a previous server crash/restart so state
        is consistent and half-committed replacements enter 'recovery_required'.
        """
        now = _utc_now_iso()
        count = 0
        with self._lock, self._get_conn() as conn:
            cur1 = conn.execute(
                """
                UPDATE editor_jobs
                SET status = 'failed',
                    stage = 'interrupted',
                    error = 'Processing interrupted by server restart',
                    message = 'Interrupted by server restart',
                    updated_at = ?
                WHERE status IN ('queued', 'snapshotting', 'resolving', 'downloading', 'processing', 'tagging_file', 'validating')
                """,
                (now,),
            )
            count += cur1.rowcount

            cur2 = conn.execute(
                """
                UPDATE editor_jobs
                SET status = 'recovery_required',
                    stage = 'recovery_required',
                    error = 'Commit interrupted by server restart; safe to retry commit',
                    message = 'Commit interrupted; retry commit to resume safely',
                    updated_at = ?
                WHERE status = 'committing'
                """,
                (now,),
            )
            count += cur2.rowcount
            conn.commit()
        return count

    @staticmethod
    def _row_to_dict(row: sqlite3.Row) -> Dict[str, Any]:
        d = dict(row)
        for src, dst in (
            ("operations_json", "operations"),
            ("output_json", "output"),
            ("snapshot_json", "snapshot"),
            ("probe_json", "probe"),
            ("result_json", "result"),
            ("reconcile_json", "reconcile"),
        ):
            raw = d.pop(src, None)
            d[dst] = json.loads(raw) if raw else None
        return d


class EditorService:
    """
    Coordinates video probing, FFmpeg job execution, metadata preservation,
    and idempotent Immich asset replacement.
    """

    def __init__(
        self,
        client: ImmichClient,
        store: EditorStore,
        work_dir: Path,
        folder: Optional[Path] = None,
        remote_prefix: Optional[str] = None,
        local_prefix: Optional[str] = None,
        ffmpeg_threads: int = 4,
        max_upload_gb: float = 10.0,
        default_quality: str = "balanced",
        trash_original: bool = True,
        checkpoint_db_path: Optional[Path] = None,
        allowed_owner_id: Optional[str] = None,
        job_ttl_hours: float = 24.0,
    ):
        self.client = client
        self.store = store
        self.work_dir = Path(work_dir).resolve()
        self.work_dir.mkdir(parents=True, exist_ok=True)
        self._cache_dir = self.work_dir / "_source_cache"
        self._cache_dir.mkdir(parents=True, exist_ok=True)
        self.folder = Path(folder).resolve() if folder else None
        self.remote_prefix = remote_prefix
        self.local_prefix = local_prefix
        self.ffmpeg_threads = ffmpeg_threads
        self.max_upload_bytes = int(max_upload_gb * 1024 * 1024 * 1024)
        self.default_quality = default_quality
        self.trash_original = trash_original
        self.checkpoint_db_path = Path(checkpoint_db_path).resolve() if checkpoint_db_path else None
        self.allowed_owner_id = str(allowed_owner_id).strip() if allowed_owner_id else None
        self.job_ttl_hours = float(job_ttl_hours)

        self.job_queue: queue.Queue = queue.Queue()
        self._proc_lock = threading.Lock()
        self._active_procs: Dict[str, subprocess.Popen] = {}
        self._cancelled_jobs: Set[str] = set()
        self._commit_locks: Dict[str, threading.Lock] = {}
        self._commit_locks_guard = threading.Lock()
        self._download_lock = threading.Lock()
        self._stop_event = threading.Event()
        self._worker_thread: Optional[threading.Thread] = None
        self._last_cleanup_ts: float = 0.0

    def _check_owner(self, asset_info: Dict[str, Any]):
        if not self.allowed_owner_id:
            return
        asset_owner = asset_info.get("ownerId")
        if asset_owner and str(asset_owner) != self.allowed_owner_id:
            raise PermissionError(
                f"Asset belongs to Immich user '{asset_owner}', outside configured editor owner '{self.allowed_owner_id}'."
            )

    def cleanup_stale_jobs(self, max_age_hours: Optional[float] = None) -> int:
        """
        Prunes temporary work directories for cancelled/failed/completed/abandoned jobs
        older than max_age_hours. Never removes recovery_required or active jobs.
        """
        ttl_hours = self.job_ttl_hours if max_age_hours is None else float(max_age_hours)
        if ttl_hours <= 0:
            return 0
        cutoff_ts = time.time() - (ttl_hours * 3600.0)
        removed = 0

        jobs = self.store.list_jobs(limit=500)
        protected_ids: Set[str] = set()
        for j in jobs:
            jid = j.get("job_id")
            status = j.get("status")
            if status in ACTIVE_JOB_STATUSES or status in ("committing", "recovery_required"):
                if jid:
                    protected_ids.add(jid)
                continue
            updated_raw = j.get("updated_at") or j.get("created_at")
            _, _, dt = parse_iso_datetime(str(updated_raw)) if updated_raw else (None, None, None)
            if dt is not None:
                job_ts = (dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt).timestamp()
                if job_ts < cutoff_ts and jid:
                    job_dir = self.work_dir / jid
                    if job_dir.is_dir():
                        shutil.rmtree(job_dir, ignore_errors=True)
                        removed += 1
                    if j.get("output_path"):
                        self.store.update_job(jid, output_path=None)

        # Also clean any orphaned directory inside work_dir not protected and older than ttl
        if self.work_dir.is_dir():
            for entry in self.work_dir.iterdir():
                if not entry.is_dir():
                    continue
                if entry.name.startswith("_") or entry.name in protected_ids:
                    continue
                try:
                    if entry.stat().st_mtime < cutoff_ts:
                        shutil.rmtree(entry, ignore_errors=True)
                        removed += 1
                except OSError:
                    pass
        return removed

    def start_worker(self):
        if self._worker_thread and self._worker_thread.is_alive():
            return
        self.store.recover_interrupted_jobs()
        self.cleanup_stale_jobs()
        self._last_cleanup_ts = time.monotonic()
        self._stop_event.clear()
        self._worker_thread = threading.Thread(target=self._worker_loop, daemon=True, name="editor-worker")
        self._worker_thread.start()

    def stop_worker(self):
        self._stop_event.set()
        with self._proc_lock:
            for jid, proc in list(self._active_procs.items()):
                try:
                    proc.terminate()
                except Exception:
                    pass
        if self._worker_thread and self._worker_thread.is_alive():
            self._worker_thread.join(timeout=5.0)

    def _worker_loop(self):
        while not self._stop_event.is_set():
            now = time.monotonic()
            if now - self._last_cleanup_ts >= 600.0:
                try:
                    self.cleanup_stale_jobs()
                except Exception:
                    pass
                self._last_cleanup_ts = now
            try:
                job_id = self.job_queue.get(timeout=0.5)
            except queue.Empty:
                continue
            try:
                self.process_job(job_id)
            except Exception as e:
                self.store.update_job(
                    job_id,
                    status="failed",
                    stage="error",
                    error=str(e),
                    message=f"Processing failed: {e}",
                )
            finally:
                self.job_queue.task_done()

    def _safe_video_ext(self, asset_info: Dict[str, Any], asset_id: str) -> str:
        orig_name = asset_info.get("originalFileName") or f"{asset_id}.mp4"
        ext = Path(orig_name).suffix.lower()
        return ext if ext in VIDEO_EXTENSIONS else ".mp4"

    def _prune_source_cache(self, asset_id: Optional[str] = None, max_age_s: int = 7200):
        """Removes cached API downloads for a finished asset or entries older than max_age_s."""
        if not self._cache_dir.is_dir():
            return
        now = time.time()
        for p in self._cache_dir.iterdir():
            if not p.is_file():
                continue
            try:
                if asset_id and p.stem == asset_id:
                    p.unlink(missing_ok=True)
                elif now - p.stat().st_mtime > max_age_s:
                    p.unlink(missing_ok=True)
            except OSError:
                pass

    def _get_or_download_cached_source(self, asset_id: str, asset_info: Dict[str, Any]) -> Path:
        """Downloads an asset once into _source_cache (atomic rename) and reuses it across probe/submit/process."""
        self._prune_source_cache(max_age_s=7200)
        ext = self._safe_video_ext(asset_info, asset_id)
        cache_path = self._cache_dir / f"{asset_id}{ext}"
        exif = asset_info.get("exifInfo") if isinstance(asset_info.get("exifInfo"), dict) else {}
        expected_size = int(exif.get("fileSizeInByte") or asset_info.get("size") or 0)

        with self._download_lock:
            if cache_path.is_file() and cache_path.stat().st_size > 0:
                if expected_size <= 0 or cache_path.stat().st_size == expected_size:
                    os.utime(cache_path, None)
                    return cache_path

            tmp_path = self._cache_dir / f".tmp_{asset_id}_{uuid.uuid4().hex[:8]}{ext}"
            try:
                self.client.download_asset(asset_id, tmp_path)
                os.replace(tmp_path, cache_path)
            except Exception:
                tmp_path.unlink(missing_ok=True)
                raise
            return cache_path

    def _acquire_video_file(self, asset_id: str, asset_info: Dict[str, Any], job_dir: Path) -> Tuple[Path, bool]:
        """Returns (local_video_path, is_temp_download)."""
        mounted = resolve_editor_asset_path(
            asset_info,
            folder=self.folder,
            remote_prefix=self.remote_prefix,
            local_prefix=self.local_prefix,
        )
        if mounted and mounted.is_file():
            return mounted, False

        cached = self._get_or_download_cached_source(asset_id, asset_info)
        dest = job_dir / f"original{cached.suffix}"
        if dest != cached:
            try:
                if dest.exists():
                    dest.unlink()
                os.link(cached, dest)
            except OSError:
                shutil.copy2(cached, dest)
        return dest, True

    def _probe_internal(self, asset_id: str) -> Tuple[Dict[str, Any], Dict[str, Any]]:
        """
        Fetches Immich metadata + probes the video stream (via local mount or cached API download)
        and returns (probe_summary, full_snapshot) without discarding local_meta fallbacks.
        """
        asset_info = self.client.get_asset_info(asset_id)
        if not asset_info or not asset_info.get("id"):
            raise RuntimeError(f"Asset '{asset_id}' not found in Immich.")
        self._check_owner(asset_info)

        mounted = resolve_editor_asset_path(
            asset_info,
            folder=self.folder,
            remote_prefix=self.remote_prefix,
            local_prefix=self.local_prefix,
        )

        if mounted and mounted.is_file():
            video_path = mounted
            source_mode = "local_mount"
        else:
            source_mode = "api_download"
            video_path = self._get_or_download_cached_source(asset_id, asset_info)

        meta = probe_video(
            video_path,
            original_file_name=asset_info.get("originalFileName"),
            date_hint=asset_info.get("fileCreatedAt"),
            metadata_hint=asset_info.get("exifInfo") if isinstance(asset_info.get("exifInfo"), dict) else None,
        )
        snapshot = capture_asset_snapshot(self.client, asset_id, local_meta=meta)
        file_size = video_path.stat().st_size if video_path.is_file() else 0

        can_lossless = (
            video_path.suffix.lower() in LOSSLESS_MP4_CONTAINERS
            and (meta.codec or "").lower() in LOSSLESS_MP4_VIDEO_CODECS
        )

        probe_info = {
            "id": str(asset_info["id"]),
            "filename": snapshot["originalFileName"],
            "duration": round(meta.duration_s, 3),
            "width": meta.display_width,
            "height": meta.display_height,
            "rawWidth": meta.width,
            "rawHeight": meta.height,
            "rotation": meta.rotation,
            "fps": round(meta.fps, 2),
            "codec": meta.codec,
            "hasAudio": meta.has_audio,
            "isHdr": meta.is_hdr,
            "canLossless": can_lossless,
            "size": file_size,
            "mimeType": asset_info.get("originalMimeType") or "video/mp4",
            "sourceMode": source_mode,
            "fileCreatedAt": snapshot.get("fileCreatedAt"),
            "dateTimeOriginal": snapshot.get("dateTimeOriginal"),
            "isFavorite": snapshot.get("isFavorite", False),
            "albums": snapshot.get("albums", []),
            "tags": snapshot.get("tags", []),
            "livePhotoVideoId": snapshot.get("livePhotoVideoId"),
            "stackId": snapshot.get("stackId"),
        }
        return probe_info, snapshot

    def probe_asset(self, asset_id: str) -> Dict[str, Any]:
        """
        Fetches Immich metadata + probes the video stream (via local mount when available)
        and returns normalized display dimensions, rotation, duration, albums, and tags.
        """
        probe_info, _ = self._probe_internal(asset_id)
        return probe_info

    def submit_job(
        self,
        asset_id: str,
        operations: Dict[str, Any],
        output: Optional[Dict[str, Any]] = None,
        enqueue: bool = True,
    ) -> Dict[str, Any]:
        """Snapshots original asset metadata, validates edit operations, and queues the job."""
        probe_info, snapshot = self._probe_internal(asset_id)
        if self.max_upload_bytes > 0 and probe_info["size"] > self.max_upload_bytes:
            raise ValueError(
                f"Video size ({probe_info['size']} bytes) exceeds configured limit "
                f"({self.max_upload_bytes} bytes)."
            )

        norm_ops = normalize_edit_operations(
            operations,
            display_width=int(probe_info["width"]),
            display_height=int(probe_info["height"]),
            duration_s=float(probe_info["duration"]),
        )
        norm_out = normalize_output_options(output, default_quality=self.default_quality)

        job_id = uuid.uuid4().hex
        job = self.store.create_job(
            job_id=job_id,
            asset_id=asset_id,
            operations=norm_ops,
            output_opts=norm_out,
            snapshot=snapshot,
            probe_info=probe_info,
        )
        if enqueue:
            self.job_queue.put(job_id)
        return job

    def process_job(self, job_id: str) -> Dict[str, Any]:
        """Executes FFmpeg processing, container metadata embedding, and output validation."""
        job = self.store.get_job(job_id)
        if not job:
            raise RuntimeError(f"Job '{job_id}' not found.")

        if job_id in self._cancelled_jobs or job["status"] == "cancelled":
            self.store.update_job(job_id, status="cancelled", stage="cancelled", message="Cancelled by user")
            return self.store.get_job(job_id) or job

        asset_id = job["asset_id"]
        snapshot = job["snapshot"] or {}
        probe_info = job["probe"] or {}
        operations = job["operations"] or {}
        output_opts = job["output"] or {}

        job_dir = self.work_dir / job_id
        job_dir.mkdir(parents=True, exist_ok=True)
        temp_downloaded = False
        source_path: Optional[Path] = None

        try:
            self.store.update_job(job_id, status="resolving", stage="resolving", progress=5.0, message="Resolving source video")
            asset_info = self.client.get_asset_info(asset_id)
            source_path, temp_downloaded = self._acquire_video_file(asset_id, asset_info, job_dir)
            self.store.update_job(job_id, source_path=str(source_path))

            local_meta = probe_video(
                source_path,
                original_file_name=snapshot.get("originalFileName"),
                date_hint=snapshot.get("dateTimeOriginal") or snapshot.get("fileCreatedAt"),
                metadata_hint={
                    "latitude": snapshot.get("latitude"),
                    "longitude": snapshot.get("longitude"),
                    "altitude": snapshot.get("altitude"),
                    "make": snapshot.get("make"),
                    "model": snapshot.get("model"),
                },
            )

            output_path = job_dir / _build_edited_filename(snapshot.get("originalFileName") or f"{asset_id}.mp4")

            trim = operations.get("trim")
            expected_duration = (
                float(trim["end"]) - float(trim["start"])
                if trim
                else max(0.1, float(probe_info.get("duration") or local_meta.duration_s or 1.0))
            )

            use_lossless = can_use_lossless_copy(
                operations=operations,
                output_opts=output_opts,
                source_path=source_path,
                video_codec=local_meta.codec,
            )

            def _run_ffmpeg_pass(lossless_flag: bool) -> Tuple[int, str]:
                cmd = build_ffmpeg_command(
                    source_path=source_path,
                    output_path=output_path,
                    operations=operations,
                    output_opts=output_opts,
                    has_audio=bool(probe_info.get("hasAudio", local_meta.has_audio)),
                    ffmpeg_threads=self.ffmpeg_threads,
                    meta_hints=local_meta,
                    input_rotation=local_meta.rotation,
                    lossless=lossless_flag,
                    is_hdr=local_meta.is_hdr,
                )
                mode_msg = (
                    "Lossless stream copy (zero quality loss)"
                    if lossless_flag
                    else "Encoding edited video with FFmpeg"
                )
                self.store.update_job(
                    job_id,
                    status="processing",
                    stage="lossless_copy" if lossless_flag else "encoding",
                    progress=10.0,
                    message=mode_msg,
                    output_path=str(output_path),
                )

                proc = subprocess.Popen(
                    cmd,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True,
                    bufsize=1,
                )
                with self._proc_lock:
                    self._active_procs[job_id] = proc

                stderr_lines: List[str] = []
                def _drain_stderr():
                    if proc.stderr:
                        for line in proc.stderr:
                            stderr_lines.append(line)

                err_thread = threading.Thread(target=_drain_stderr, daemon=True)
                err_thread.start()

                last_progress_update = 0.0
                if proc.stdout:
                    for raw_line in proc.stdout:
                        line = raw_line.strip()
                        if job_id in self._cancelled_jobs or self._stop_event.is_set():
                            proc.terminate()
                            break
                        if line.startswith("out_time_us="):
                            try:
                                out_us = int(line.split("=", 1)[1])
                                pct = min(88.0, 10.0 + (out_us / 1_000_000.0 / expected_duration) * 78.0)
                                now = time.monotonic()
                                if now - last_progress_update >= 0.4:
                                    self.store.update_job(job_id, progress=round(pct, 1))
                                    last_progress_update = now
                            except (ValueError, ZeroDivisionError):
                                pass

                rc_val = proc.wait()
                err_thread.join(timeout=2.0)
                with self._proc_lock:
                    self._active_procs.pop(job_id, None)
                return rc_val, "".join(stderr_lines[-10:]).strip()

            rc, err_msg = _run_ffmpeg_pass(use_lossless)
            # If lossless stream-copy failed due to container/audio stream incompatibility, fallback to re-encode
            if rc != 0 and use_lossless and job_id not in self._cancelled_jobs and not self._stop_event.is_set():
                use_lossless = False
                rc, err_msg = _run_ffmpeg_pass(False)

            if job_id in self._cancelled_jobs:
                self._cancelled_jobs.discard(job_id)
                shutil.rmtree(job_dir, ignore_errors=True)
                self.store.update_job(job_id, status="cancelled", stage="cancelled", output_path=None, message="Cancelled by user")
                return self.store.get_job(job_id) or job

            if self._stop_event.is_set():
                shutil.rmtree(job_dir, ignore_errors=True)
                self.store.update_job(
                    job_id,
                    status="failed",
                    stage="interrupted",
                    output_path=None,
                    error="Processing interrupted by server shutdown",
                    message="Interrupted by server shutdown",
                )
                return self.store.get_job(job_id) or job

            if rc != 0:
                raise RuntimeError(err_msg or f"ffmpeg exited with code {rc}")

            # Embed container metadata (timestamps, GPS, Make/Model) without stale geometry
            self.store.update_job(
                job_id,
                status="tagging_file",
                stage="metadata",
                progress=92.0,
                message="Preserving container timestamps & EXIF metadata",
            )
            copy_video_container_metadata(
                source_video=source_path,
                dest_video=output_path,
                meta=local_meta,
                date_override=snapshot.get("dateTimeOriginal") or snapshot.get("fileCreatedAt"),
            )

            # Validate output
            self.store.update_job(
                job_id,
                status="validating",
                stage="validating",
                progress=96.0,
                message="Validating output video streams",
            )
            result_info = validate_processed_video(output_path, operations, lossless=use_lossless)

            self.store.update_job(
                job_id,
                status="ready_to_commit",
                stage="ready_to_commit",
                progress=100.0,
                message="Ready to preview or Save & Replace",
                result=result_info,
            )
            return self.store.get_job(job_id) or job

        except Exception as e:
            if self._stop_event.is_set():
                self.store.update_job(
                    job_id,
                    status="failed",
                    stage="interrupted",
                    error="Processing interrupted by server shutdown",
                    message="Interrupted by server shutdown",
                )
            else:
                self.store.update_job(
                    job_id,
                    status="failed",
                    stage="error",
                    error=str(e),
                    message=f"Failed: {e}",
                )
            raise
        finally:
            self._cancelled_jobs.discard(job_id)
            if temp_downloaded and source_path and source_path.exists():
                try:
                    source_path.unlink()
                except OSError:
                    pass

    def cancel_job(self, job_id: str) -> Dict[str, Any]:
        job = self.store.get_job(job_id)
        if not job:
            raise KeyError(f"Job '{job_id}' not found.")
        if job["status"] in ("completed", "cancelled"):
            return job

        self._cancelled_jobs.add(job_id)
        proc: Optional[subprocess.Popen] = None
        with self._proc_lock:
            proc = self._active_procs.get(job_id)
            if proc:
                try:
                    proc.terminate()
                except Exception:
                    pass

        if proc:
            try:
                proc.wait(timeout=3.0)
            except Exception:
                try:
                    proc.kill()
                    proc.wait(timeout=1.0)
                except Exception:
                    pass

        job_dir = self.work_dir / job_id
        if job_dir.exists():
            shutil.rmtree(job_dir, ignore_errors=True)

        updated = self.store.update_job(
            job_id,
            status="cancelled",
            stage="cancelled",
            output_path=None,
            message="Job cancelled",
        )
        return updated or job

    def delete_job(self, job_id: str) -> bool:
        job = self.store.get_job(job_id)
        if not job:
            return False
        if job["status"] in ACTIVE_JOB_STATUSES or job["status"] == "committing":
            self.cancel_job(job_id)
        job_dir = self.work_dir / job_id
        if job_dir.exists():
            shutil.rmtree(job_dir, ignore_errors=True)
        self._cancelled_jobs.discard(job_id)
        with self._commit_locks_guard:
            self._commit_locks.pop(job_id, None)
        return self.store.delete_job(job_id)

    def _get_commit_lock(self, job_id: str) -> threading.Lock:
        with self._commit_locks_guard:
            if job_id not in self._commit_locks:
                self._commit_locks[job_id] = threading.Lock()
            return self._commit_locks[job_id]

    def _sync_checkpoint_if_present(
        self,
        old_asset_id: str,
        new_asset_id: str,
        result_info: Optional[Dict[str, Any]] = None,
    ):
        """
        Best-effort direct SQLite update to detection_checkpoint.sqlite (without loading
        all rows into memory) so immich-static tracks the replaced video's new asset ID.
        """
        if not self.checkpoint_db_path or not self.checkpoint_db_path.is_file():
            return
        try:
            conn = sqlite3.connect(str(self.checkpoint_db_path), timeout=30.0)
            try:
                conn.execute("PRAGMA busy_timeout = 30000")
                conn.row_factory = sqlite3.Row
                row = conn.execute("SELECT * FROM videos WHERE asset_id = ?", (old_asset_id,)).fetchone()
                if not row:
                    return
                row_dict = dict(row)
                row_dict["asset_id"] = new_asset_id
                if result_info:
                    if result_info.get("width"):
                        row_dict["width"] = int(result_info["width"])
                    if result_info.get("height"):
                        row_dict["height"] = int(result_info["height"])
                    if result_info.get("duration") is not None:
                        row_dict["duration_s"] = str(result_info["duration"])
                cols = list(row_dict.keys())
                placeholders = ", ".join("?" for _ in cols)
                conn.execute(
                    f"INSERT OR REPLACE INTO videos ({', '.join(cols)}) VALUES ({placeholders})",
                    [row_dict[c] for c in cols],
                )
                conn.execute("DELETE FROM videos WHERE asset_id = ?", (old_asset_id,))
                conn.commit()
            finally:
                conn.close()
        except Exception as e:
            print(f"⚠️  [EDITOR] Failed to sync checkpoint DB for {old_asset_id} -> {new_asset_id}: {e}")

    def enqueue_commit(self, job_id: str, trash_original: Optional[bool] = None) -> Dict[str, Any]:
        """Starts commit_job asynchronously on a background thread and returns immediately."""
        job = self.store.get_job(job_id)
        if not job:
            raise KeyError(f"Job '{job_id}' not found.")
        if job["status"] in ("completed", "committing"):
            return job
        if job["status"] not in ("ready_to_commit", "recovery_required"):
            raise ValueError(f"Job '{job_id}' is in state '{job['status']}' and cannot be committed.")

        updated = self.store.update_job(
            job_id,
            status="committing",
            stage="queued_commit",
            progress=5.0,
            message="Starting upload & metadata replacement",
            error=None,
        ) or job

        def _run():
            try:
                self.commit_job(job_id, trash_original=trash_original, allow_committing_status=True)
            except Exception:
                # commit_job already persisted error & recovery_required / ready_to_commit state
                pass

        t = threading.Thread(target=_run, daemon=True, name=f"commit-{job_id[:8]}")
        t.start()
        return updated

    def commit_job(
        self,
        job_id: str,
        trash_original: Optional[bool] = None,
        allow_committing_status: bool = False,
    ) -> Dict[str, Any]:
        """
        Idempotently commits a processed video to Immich:
        1. Re-verifies original asset hasn't changed concurrently.
        2. Uploads processed MP4 (resuming if replacement journal already recorded new_asset_id).
        3. Waits/verifies new asset in Immich.
        4. Reconciles & verifies ALL albums, tags, timestamps, GPS, description, favorite, visibility.
        5. Moves original to Immich Trash (force=False) only after verification passes.
        """
        lock = self._get_commit_lock(job_id)
        with lock:
            job = self.store.get_job(job_id)
            if not job:
                raise KeyError(f"Job '{job_id}' not found.")

            if job["status"] == "completed":
                return {
                    "status": "completed",
                    "jobId": job_id,
                    "oldAssetId": job["asset_id"],
                    "newAssetId": job["new_asset_id"],
                    "reconcile": job.get("reconcile"),
                }

            allowed_states = ("ready_to_commit", "recovery_required", "committing") if allow_committing_status else ("ready_to_commit", "recovery_required")
            if job["status"] not in allowed_states:
                raise ValueError(f"Job '{job_id}' is in state '{job['status']}' and cannot be committed.")

            old_asset_id = job["asset_id"]
            snapshot = job["snapshot"] or {}
            output_path = Path(job["output_path"] or "")
            if not output_path.is_file():
                raise RuntimeError("Processed video file is missing; cannot commit.")

            should_trash = self.trash_original if trash_original is None else bool(trash_original)
            journal = self.store.get_replacement(job_id)
            new_asset_id: Optional[str] = (journal or {}).get("new_asset_id") or job.get("new_asset_id")

            self.store.update_job(job_id, status="committing", stage="verifying_original", progress=6.0, message="Checking original asset")

            try:
                # 1. Check original still exists and hasn't been trashed/modified concurrently (unless resuming after upload)
                orig_info = self.client.get_asset_info(old_asset_id)
                if not orig_info or not orig_info.get("id"):
                    raise RuntimeError(f"Original asset '{old_asset_id}' no longer exists in Immich.")
                self._check_owner(orig_info)
                if not new_asset_id and orig_info.get("isTrashed"):
                    raise RuntimeError(f"Original asset '{old_asset_id}' is already in Immich Trash; aborting commit.")
                if not new_asset_id and snapshot.get("checksum") and orig_info.get("checksum"):
                    if snapshot["checksum"] != orig_info["checksum"]:
                        raise RuntimeError("Original asset checksum changed since editing started; aborting commit.")

                # 2. Upload processed MP4 (if not already uploaded in a previous interrupted attempt)
                if not new_asset_id:
                    self.store.update_job(job_id, stage="uploading", progress=10.0, message="Uploading edited video to Immich")
                    self.store.upsert_replacement(job_id, old_asset_id, state="uploading", snapshot=snapshot)

                    last_upload_pct_ts = [0.0]

                    def _on_upload_progress(sent: int, total: int):
                        if total <= 0:
                            return
                        now = time.monotonic()
                        if now - last_upload_pct_ts[0] < 0.4 and sent < total:
                            return
                        last_upload_pct_ts[0] = now
                        frac = min(1.0, sent / total)
                        pct = round(10.0 + frac * 65.0, 1)
                        self.store.update_job(
                            job_id,
                            progress=pct,
                            message=f"Uploading edited video ({int(frac * 100)}%)",
                        )

                    result_meta = job.get("result") or {}
                    dur_ms = _format_immich_duration(float(result_meta.get("duration") or 0.0))
                    upload_kwargs = dict(
                        created_at=snapshot.get("fileCreatedAt") or snapshot.get("dateTimeOriginal"),
                        modified_at=snapshot.get("fileModifiedAt") or snapshot.get("fileCreatedAt"),
                        device_asset_id=f"edit-{old_asset_id[:8]}-{job_id[:8]}",
                        device_id="immich-static-editor",
                        is_favorite=bool(snapshot.get("isFavorite", False)),
                        is_archived=bool(snapshot.get("isArchived", False)) if snapshot.get("isArchived") is not None else None,
                        visibility=snapshot.get("visibility"),
                        duration=dur_ms,
                        filename_override=output_path.name,
                        progress_callback=_on_upload_progress,
                    )
                    try:
                        upload_res = self.client.upload_asset(output_path, **upload_kwargs)
                    except RuntimeError as e:
                        # Fallback for older/alternate Immich schemas if 'duration' format is rejected
                        if "400" in str(e) and "duration" in str(e).lower():
                            upload_kwargs["duration"] = None
                            upload_res = self.client.upload_asset(output_path, **upload_kwargs)
                        else:
                            raise
                    if not upload_res or not upload_res.get("id"):
                        raise RuntimeError(f"Immich upload did not return a new asset ID: {upload_res}")
                    if str(upload_res.get("status", "")).lower() == "duplicate":
                        raise RuntimeError(
                            f"Immich treated edited upload as a duplicate of existing asset '{upload_res['id']}'; aborting commit."
                        )

                    new_asset_id = str(upload_res["id"])
                    self.store.update_job(job_id, new_asset_id=new_asset_id, progress=78.0)
                    self.store.upsert_replacement(
                        job_id,
                        old_asset_id,
                        state="uploaded",
                        new_asset_id=new_asset_id,
                        snapshot=snapshot,
                    )

                # 3. Wait for Immich to expose the new asset
                self.store.update_job(job_id, stage="verifying_upload", progress=82.0, message="Verifying uploaded asset")
                verified_asset = None
                for _ in range(10):
                    try:
                        info = self.client.get_asset_info(new_asset_id)
                        if info and info.get("id"):
                            verified_asset = info
                            break
                    except Exception:
                        pass
                    time.sleep(0.5)
                if not verified_asset:
                    raise RuntimeError(f"Uploaded asset '{new_asset_id}' could not be verified via Immich API.")

                # 4. Reconcile & verify albums, tags, timestamps, GPS, description, favorite, visibility
                self.store.update_job(job_id, stage="reconciling_metadata", progress=90.0, message="Restoring albums, tags & metadata")
                self.store.upsert_replacement(job_id, old_asset_id, state="reconciling_metadata", new_asset_id=new_asset_id)
                reconcile_report = reconcile_and_verify_metadata(
                    client=self.client,
                    old_asset_id=old_asset_id,
                    new_asset_id=new_asset_id,
                    snapshot=snapshot,
                )
                self.store.update_job(job_id, reconcile=reconcile_report)

                # 5. Trash original ONLY after metadata verification passed
                trashed = bool((journal or {}).get("trashedOriginal", False))
                if should_trash and not trashed:
                    self.store.update_job(job_id, stage="trashing_original", progress=96.0, message="Moving original video to Immich Trash")
                    self.client.delete_assets([old_asset_id], force=False)
                    trashed = True

                self.store.upsert_replacement(
                    job_id,
                    old_asset_id,
                    state="completed",
                    new_asset_id=new_asset_id,
                    reconcile=reconcile_report,
                    trashed_original=trashed,
                )
                self._sync_checkpoint_if_present(old_asset_id, new_asset_id, result_info=job.get("result"))

                self.store.update_job(
                    job_id,
                    status="completed",
                    stage="completed",
                    progress=100.0,
                    output_path=None,
                    message="Replacement completed safely",
                    new_asset_id=new_asset_id,
                    reconcile=reconcile_report,
                    completed_at=_utc_now_iso(),
                )

                # Cleanup temp directory & cached source after successful commit
                job_dir = self.work_dir / job_id
                if job_dir.exists():
                    shutil.rmtree(job_dir, ignore_errors=True)
                self._prune_source_cache(asset_id=old_asset_id)
                with self._commit_locks_guard:
                    self._commit_locks.pop(job_id, None)

                return {
                    "status": "completed",
                    "jobId": job_id,
                    "oldAssetId": old_asset_id,
                    "newAssetId": new_asset_id,
                    "trashedOriginal": trashed,
                    "reconcile": reconcile_report,
                }

            except Exception as e:
                state = "recovery_required" if new_asset_id else "ready_to_commit"
                self.store.upsert_replacement(
                    job_id,
                    old_asset_id,
                    state=state,
                    new_asset_id=new_asset_id,
                    error=str(e),
                )
                self.store.update_job(
                    job_id,
                    status=state,
                    stage=state,
                    error=str(e),
                    message=f"Commit failed: {e}",
                )
                raise
