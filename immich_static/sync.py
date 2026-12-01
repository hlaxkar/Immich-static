"""
immich_static.sync — Immich REST API bridge for syncing tags, albums, metrics, and frame uploads.
"""

import os
import sys
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple

from immich_static.client import ImmichClient
from immich_static.core import (
    CHECKPOINT_FILENAME,
    SENSITIVITY_PRESETS,
    Checkpoint,
    format_bytes,
    format_duration,
)


_TAG_CACHE: Dict[str, str] = {}
_ALBUM_CACHE: Dict[str, str] = {}


def get_or_create_tag_id(client: ImmichClient, tag_name: str) -> str:
    """Retrieves or creates a tag ID in Immich, using in-memory cache."""
    global _TAG_CACHE
    if tag_name in _TAG_CACHE:
        return _TAG_CACHE[tag_name]
    existing_tags = client.get_tags()
    for t in existing_tags:
        if t.get("name") == tag_name and "id" in t:
            _TAG_CACHE[tag_name] = t["id"]
            return t["id"]
    new_tag = client.create_tag(tag_name)
    tid = new_tag["id"]
    _TAG_CACHE[tag_name] = tid
    return tid


def get_or_create_album_id(client: ImmichClient, album_name: str) -> str:
    """Retrieves or creates an album ID in Immich, using in-memory cache."""
    global _ALBUM_CACHE
    if album_name in _ALBUM_CACHE:
        return _ALBUM_CACHE[album_name]
    existing_albums = client.get_albums()
    for a in existing_albums:
        if a.get("albumName") == album_name and "id" in a:
            _ALBUM_CACHE[album_name] = a["id"]
            return a["id"]
    new_album = client.create_album(album_name)
    aid = new_album["id"]
    _ALBUM_CACHE[album_name] = aid
    return aid


def cleanup_legacy_tags(client: ImmichClient) -> int:
    """Deletes legacy classifier tags (video:static, video:review, video:dynamic) from Immich."""
    tag_names = {
        os.environ.get("TAG_STATIC", "video:static"),
        os.environ.get("TAG_REVIEW", "video:review"),
        os.environ.get("TAG_DYNAMIC", "video:dynamic"),
    }
    existing_tags = client.get_tags()
    deleted_count = 0
    for t in existing_tags:
        if isinstance(t, dict) and t.get("name") in tag_names:
            tid = t.get("id")
            tname = t.get("name")
            print(f"🧹 Deleting legacy tag '{tname}' (ID: {tid})...")
            client.delete_tag(tid)
            deleted_count += 1
    if deleted_count > 0:
        print(f"✅ Removed {deleted_count} legacy classification tag(s) from Immich.\n")
    else:
        print("ℹ️  No legacy classification tags found in Immich.\n")
    return deleted_count


def sync_single_asset(
    client: ImmichClient,
    asset_id: str,
    decision: str,
    sync_albums: bool = True,
    include_dynamic: bool = True,
    dry_run: bool = False,
    **kwargs: Any,
) -> Dict[str, Any]:
    """
    Directly syncs a single classified video asset to Immich Albums in O(1) time.
    Adds asset to target album and removes it from opposing classification albums.
    """
    if decision not in ("static", "review", "dynamic"):
        return {"status": "skipped", "reason": f"unhandled decision: {decision}"}
    if decision == "dynamic" and not include_dynamic:
        return {"status": "skipped", "reason": "dynamic excluded"}

    album_name_map = {
        "static": os.environ.get("ALBUM_STATIC", "[Static] Videos"),
        "review": os.environ.get("ALBUM_REVIEW", "[Review] Videos"),
        "dynamic": os.environ.get("ALBUM_DYNAMIC", "[Dynamic] Videos"),
    }

    target_album = album_name_map[decision]
    res = {"asset_id": asset_id, "decision": decision, "album_added": False}

    if sync_albums:
        if dry_run:
            print(f"   🔍 [DRY-RUN] Would add {asset_id} to album '{target_album}'")
        else:
            try:
                # Remove from opposing classification albums first to prevent multi-album overlap
                for opp_dec, opp_name in album_name_map.items():
                    if opp_dec != decision:
                        try:
                            opp_aid = get_or_create_album_id(client, opp_name)
                            client.remove_assets_from_album(opp_aid, [asset_id])
                        except Exception:
                            pass

                aid = get_or_create_album_id(client, target_album)
                added_count, _ = client.add_assets_to_album(aid, [asset_id])
                res["album_added"] = (added_count > 0)
            except Exception as e:
                print(f"⚠️  Failed to add asset {asset_id} to album '{target_album}': {e}")

    return res


def reconcile_single_asset_albums(
    client: ImmichClient,
    ckpt: Checkpoint,
    asset_id: str,
    dry_run: bool = False,
) -> Dict[str, Any]:
    """
    Reconciles albums for a single asset.
    If present in multiple classification albums, resolves to [Review] Videos only.
    Non-classification user albums (e.g. Pets) are never modified.
    """
    album_name_map = {
        "static": os.environ.get("ALBUM_STATIC", "[Static] Videos"),
        "review": os.environ.get("ALBUM_REVIEW", "[Review] Videos"),
        "dynamic": os.environ.get("ALBUM_DYNAMIC", "[Dynamic] Videos"),
    }

    existing_albums = client.get_albums()
    albums_by_name = {a.get("albumName"): a for a in existing_albums if isinstance(a, dict) and a.get("albumName")}

    active_albums = []
    album_objs = {}
    for dec, alb_name in album_name_map.items():
        alb = albums_by_name.get(alb_name)
        if alb:
            album_objs[dec] = alb
            assets_in_alb = client.get_album_assets(alb["id"])
            if asset_id in assets_in_alb:
                active_albums.append(dec)

    db_row = ckpt.get(asset_id)
    now_iso = datetime.now().isoformat()

    result: Dict[str, Any] = {
        "status": "ok",
        "asset_id": asset_id,
        "active_albums": active_albums,
        "decision": None,
        "conflict": False,
        "album_changes": [],
    }

    if len(active_albums) > 1:
        # CONFLICT: Present in multiple classification albums!
        result["conflict"] = True
        result["decision"] = "review"
        target_album_name = album_name_map["review"]

        if not dry_run:
            # 1. Remove from Static and Dynamic albums ONLY (Pets/etc untouched)
            for dec in active_albums:
                if dec != "review" and dec in album_objs:
                    client.remove_assets_from_album(album_objs[dec]["id"], [asset_id])
                    result["album_changes"].append(f"removed from {album_name_map[dec]}")

            # 2. Add to Review album
            rev_alb = album_objs.get("review")
            if not rev_alb:
                rev_alb = client.create_album(target_album_name)
            client.add_assets_to_album(rev_alb["id"], [asset_id])
            result["album_changes"].append(f"added to {target_album_name}")

            # 3. Update SQLite
            ckpt.update_decision(asset_id, "review", user_curated=1)
            ckpt.update_sync_status(asset_id, target_album_name, now_iso)

    elif len(active_albums) == 1:
        target_decision = active_albums[0]
        target_album_name = album_name_map[target_decision]
        result["decision"] = target_decision

        if not dry_run:
            ckpt.update_decision(asset_id, target_decision, user_curated=1)
            ckpt.update_sync_status(asset_id, target_album_name, now_iso)

    else:
        # len(active_albums) == 0: Not in any classification album
        if db_row and (db_row.get("synced_album") or db_row.get("synced_tag") or db_row.get("synced_at")):
            result["decision"] = "dynamic"
            if not dry_run:
                ckpt.update_decision(asset_id, "dynamic", user_curated=1)
                ckpt.update_sync_status(asset_id, None, now_iso)
        else:
            result["status"] = "skipped"
            result["reason"] = "unsynced asset has no classification album"

    return result


def sync_immich(
    client: ImmichClient,
    ckpt: Checkpoint,
    dry_run: bool = False,
    sync_albums: bool = True,
    include_dynamic: bool = False,
    prune: bool = False,
):
    """Syncs classified assets from SQLite checkpoint to Immich Albums."""
    # 1. Fetch Immich Assets & Build Lookup Maps
    immich_videos = client.get_all_video_assets()

    path_to_asset: Dict[str, Dict[str, Any]] = {}
    name_to_assets: Dict[str, List[Dict[str, Any]]] = {}

    for asset in immich_videos:
        aid = asset.get("id")
        orig_path = asset.get("originalPath") or ""
        orig_name = asset.get("originalFileName") or Path(orig_path).name

        if orig_path:
            norm_path = os.path.normpath(orig_path)
            path_to_asset[norm_path] = asset
            path_to_asset[Path(orig_path).name] = asset

        if orig_name:
            name_to_assets.setdefault(orig_name, []).append(asset)

    # Prune orphaned records if requested
    if prune:
        active_aids = {a["id"] for a in immich_videos}
        active_fns = set(path_to_asset.keys())
        pruned_count = ckpt.prune_missing(active_aids, active_fns)
        if pruned_count > 0:
            print(f"🧹 Pruned {pruned_count} orphaned checkpoint record(s) no longer in Immich.\n")

    # 2. Match Checkpoint Entries
    all_rows = ckpt.all_rows()
    print(f"📊 Checkpoint contains {len(all_rows)} classified videos.")

    grouped_asset_ids: Dict[str, List[str]] = {
        "static": [],
        "review": [],
        "dynamic": [],
    }

    matched_count = 0
    unmatched_count = 0

    for r in all_rows:
        decision = r.get("decision")
        if decision not in ("static", "review", "dynamic"):
            continue
        if decision == "dynamic" and not include_dynamic:
            continue

        aid = r.get("asset_id")
        if aid and aid in {a["id"] for a in immich_videos}:
            grouped_asset_ids[decision].append(aid)
            matched_count += 1
            continue

        filename_str = r.get("filename", "")
        file_path = Path(filename_str)
        file_name = file_path.name
        matched_asset = None

        norm_full = os.path.normpath(filename_str)
        if norm_full in path_to_asset:
            matched_asset = path_to_asset[norm_full]
        elif file_name in name_to_assets and len(name_to_assets[file_name]) == 1:
            matched_asset = name_to_assets[file_name][0]
        else:
            for p, a in path_to_asset.items():
                if filename_str.endswith(p) or p.endswith(str(file_path.name)):
                    matched_asset = a
                    break

        if matched_asset:
            aid = matched_asset["id"]
            grouped_asset_ids[decision].append(aid)
            matched_count += 1
            if not r.get("asset_id"):
                r["asset_id"] = aid
                ckpt.record(aid, r)
        else:
            unmatched_count += 1

    print(f"🔗 Match Results:")
    print(f"   • Matched Immich Assets : {matched_count}")
    if unmatched_count > 0:
        print(f"   • Unmatched/Deleted     : {unmatched_count} (in DB, not in Immich)")
    print(f"   • Static candidates     : {len(grouped_asset_ids['static'])}")
    print(f"   • Review candidates     : {len(grouped_asset_ids['review'])}")
    if include_dynamic:
        print(f"   • Dynamic candidates    : {len(grouped_asset_ids['dynamic'])}")
    print()

    album_name_map = {
        "static": "[Static] Videos",
        "review": "[Review] Videos",
        "dynamic": "[Dynamic] Videos",
    }

    # 3. Synchronize Immich Managed Albums
    if sync_albums:
        print("📁 Syncing Immich Albums...")
        existing_albums = client.get_albums()
        albums_by_name = {a.get("albumName"): a for a in existing_albums if isinstance(a, dict) and a.get("albumName")}

        album_ids: Dict[str, str] = {}
        album_existing_assets: Dict[str, Set[str]] = {}

        for decision in ("static", "review", "dynamic"):
            target_album_name = album_name_map[decision]
            album = albums_by_name.get(target_album_name)
            if not album:
                if dry_run:
                    print(f"   🔍 [DRY-RUN] Would create Album '{target_album_name}'")
                    album_id = f"dry-run-{decision}-id"
                    existing_in_album = set()
                else:
                    print(f"   📁 Creating Album '{target_album_name}'...")
                    album = client.create_album(target_album_name)
                    album_id = album["id"]
                    existing_in_album = set()
            else:
                album_id = album["id"]
                existing_in_album = client.get_album_assets(album_id) if not dry_run else set()

            album_ids[decision] = album_id
            album_existing_assets[decision] = existing_in_album

        for decision, asset_ids in grouped_asset_ids.items():
            if not asset_ids:
                continue
            target_album_name = album_name_map[decision]
            album_id = album_ids[decision]
            existing_in_album = album_existing_assets[decision]

            # Remove reclassified assets from opposing classification albums (Pets/etc untouched)
            if not dry_run:
                for opp_decision in ("static", "review", "dynamic"):
                    if opp_decision != decision:
                        opp_existing = album_existing_assets.get(opp_decision, set())
                        to_remove = [aid for aid in asset_ids if aid in opp_existing]
                        if to_remove:
                            client.remove_assets_from_album(album_ids[opp_decision], to_remove)
                            opp_existing.difference_update(to_remove)

            to_add = []
            for aid in asset_ids:
                if aid in existing_in_album:
                    continue
                parent_id = client.find_parent_motion_photo(aid) if not dry_run else None
                if parent_id and parent_id in existing_in_album:
                    continue
                to_add.append(aid)

            print(f"   📦 Album '{target_album_name}':")
            print(f"      • Total classified : {len(asset_ids)}")
            print(f"      • Already in album : {len(existing_in_album)}")
            print(f"      • New to add       : {len(to_add)}")

            if to_add:
                if dry_run:
                    print(f"      🔍 [DRY-RUN] Would add {len(to_add)} assets to '{target_album_name}'")
                else:
                    added_count, _ = client.add_assets_to_album(album_id, to_add)
                    print(f"      ✅ Added {added_count} assets to '{target_album_name}'.")
        print()

    # 4. Track Sync State in SQLite Checkpoint
    if not dry_run and sync_albums:
        now_iso = datetime.now().isoformat()
        sync_updates = []
        for decision, asset_ids in grouped_asset_ids.items():
            target_album_name = album_name_map[decision]
            for aid in asset_ids:
                sync_updates.append((aid, target_album_name, now_iso))
        if sync_updates:
            ckpt.update_sync_status_batch(sync_updates)


def restore_checkpoint_decisions(ckpt: Checkpoint, sensitivity: str = "medium") -> int:
    """Restores classifications in SQLite checkpoint database from recorded motion scores."""
    from immich_static.core import compute_confidence, evaluate_decision
    thresholds = SENSITIVITY_PRESETS.get(sensitivity, SENSITIVITY_PRESETS["medium"])

    rows = ckpt.all_rows()
    restored_counts = {"static": 0, "review": 0, "dynamic": 0}
    batch_updates = []

    for r in rows:
        g_str = r.get("global_motion_score")
        z_str = r.get("active_zone_ratio")
        if not g_str or not z_str:
            continue
        try:
            global_motion = float(g_str)
            active_ratio = float(z_str)
            duration = float(r.get("duration_s") or 0.0)
        except (ValueError, TypeError):
            continue

        # Legacy scale migration: if motion was stored normalized in [0.0, 1.0], rescale to [0, 255]
        if global_motion <= 1.0 and active_ratio <= 1.0 and duration > 0:
            global_motion *= 255.0

        conf = compute_confidence(global_motion, active_ratio, cfg=thresholds, duration=duration)
        new_dec, conf_str = evaluate_decision(conf, thresholds)

        aid = r.get("asset_id")
        fn = r.get("filename")
        key = aid or fn
        if key:
            batch_updates.append((key, new_dec, conf_str))
            restored_counts[new_dec] += 1

    if batch_updates:
        ckpt.update_decisions_batch(batch_updates)

    print("🔄 Restored Checkpoint Classifications from Raw Motion Scores:")
    print(f"   • Static  : {restored_counts['static']}")
    print(f"   • Review  : {restored_counts['review']}")
    print(f"   • Dynamic : {restored_counts['dynamic']}")
    print()
    return sum(restored_counts.values())


def pull_immich_to_checkpoint(
    client: ImmichClient,
    ckpt: Checkpoint,
    dry_run: bool = False,
    **kwargs: Any,
) -> Dict[str, Any]:
    """
    Pulls classification state from Immich Albums into local SQLite database.
    Albums are authoritative. Multi-album conflicts resolve to [Review] Videos only.
    Non-classification user albums (e.g. Pets, Vacation) are completely ignored.
    Preserves newly detected local videos that have not yet been synced.
    """
    print("📥 Pulling classification albums from Immich into local SQLite database...")

    album_name_map = {
        "static": os.environ.get("ALBUM_STATIC", "[Static] Videos"),
        "review": os.environ.get("ALBUM_REVIEW", "[Review] Videos"),
        "dynamic": os.environ.get("ALBUM_DYNAMIC", "[Dynamic] Videos"),
    }

    albums = client.get_albums()
    albums_by_name = {a.get("albumName"): a for a in albums if isinstance(a, dict) and a.get("albumName")}

    static_album = albums_by_name.get(album_name_map["static"])
    review_album = albums_by_name.get(album_name_map["review"])
    dynamic_album = albums_by_name.get(album_name_map["dynamic"])

    if not static_album and not review_album and not dynamic_album:
        print(f"❌ Error: None of the classification albums ('{album_name_map['static']}', '{album_name_map['review']}', '{album_name_map['dynamic']}') exist in Immich.")
        print("   Did you run `immich-static sync` first to initialize albums?")
        return {"status": "error", "message": "No classification albums found"}

    static_ids = client.get_album_assets(static_album["id"]) if static_album else set()
    review_ids = client.get_album_assets(review_album["id"]) if review_album else set()
    dynamic_ids = client.get_album_assets(dynamic_album["id"]) if dynamic_album else set()

    print(f"   • Album '{album_name_map['static']}': {len(static_ids)} assets")
    print(f"   • Album '{album_name_map['review']}': {len(review_ids)} assets")
    print(f"   • Album '{album_name_map['dynamic']}': {len(dynamic_ids)} assets")
    print()

    all_rows = ckpt.all_rows()
    if not all_rows:
        print("⚠️  Checkpoint database is empty. No local records to update.")
        return {"status": "ok", "updated": 0}

    row_by_aid = {r.get("asset_id"): r for r in all_rows if r.get("asset_id")}

    # Candidates:
    # 1. Any asset having membership in at least one of the 3 managed classification albums
    # 2. Any asset in SQLite that was previously synced (synced_album, synced_tag, or synced_at set)
    managed_union = static_ids | review_ids | dynamic_ids
    previously_synced_aids = {
        r.get("asset_id") for r in all_rows
        if r.get("asset_id") and (r.get("synced_album") or r.get("synced_tag") or r.get("synced_at"))
    }
    candidate_aids = managed_union | previously_synced_aids

    changes: Dict[str, List[Tuple[str, str, str]]] = {}
    conflicts_resolved: List[Tuple[str, str, List[str]]] = []
    album_additions: Dict[str, List[str]] = {"static": [], "review": [], "dynamic": []}
    album_removals: Dict[str, List[str]] = {"static": [], "review": [], "dynamic": []}
    protected_unsynced_count = 0

    now_iso = datetime.now().isoformat()
    db_decision_updates: List[Tuple[str, str, Optional[str]]] = []
    db_sync_updates: List[Tuple[str, Optional[str], Optional[str]]] = []

    for aid in candidate_aids:
        r = row_by_aid.get(aid)
        old_decision = r.get("decision", "") if r else None
        fname = (r.get("original_file_name") or Path(r.get("filename", "")).name) if r else f"asset-{aid[:8]}"

        active_albums = []
        if aid in static_ids:
            active_albums.append("static")
        if aid in review_ids:
            active_albums.append("review")
        if aid in dynamic_ids:
            active_albums.append("dynamic")

        target_decision = None
        target_album_name = None

        if len(active_albums) > 1:
            # CONFLICT: Asset is in multiple classification albums!
            # Resolve to [Review] only, and remove from other classification albums (Pets/etc untouched).
            target_decision = "review"
            target_album_name = album_name_map["review"]
            conflicts_resolved.append((aid, fname, active_albums))

            if "static" in active_albums:
                album_removals["static"].append(aid)
            if "dynamic" in active_albums:
                album_removals["dynamic"].append(aid)
            if "review" not in active_albums:
                album_additions["review"].append(aid)

        elif len(active_albums) == 1:
            # Exactly one classification album present
            target_decision = active_albums[0]
            target_album_name = album_name_map[target_decision]

        else:
            # len(active_albums) == 0: Not in any of the 3 classification albums!
            if r and (r.get("synced_album") or r.get("synced_tag") or r.get("synced_at")):
                # Was previously synced, but user removed it from albums in Immich UI!
                target_decision = "dynamic"
                target_album_name = None
            else:
                # Never synced: preserve newly detected state!
                continue

        # Record changes for SQLite update
        if r:
            if target_decision and target_decision != old_decision:
                change_key = f"{old_decision}_to_{target_decision}"
                changes.setdefault(change_key, []).append((aid, fname, target_decision))
                db_decision_updates.append((aid, target_decision, None))
            db_sync_updates.append((aid, target_album_name, now_iso))

    # Calculate newly detected videos preserved
    for r in all_rows:
        aid = r.get("asset_id")
        if aid and aid not in candidate_aids and not r.get("synced_album") and not r.get("synced_tag") and not r.get("synced_at"):
            protected_unsynced_count += 1

    # Execute DB updates
    if not dry_run:
        if db_decision_updates:
            ckpt.update_decisions_batch(db_decision_updates, user_curated=1)
        if db_sync_updates:
            ckpt.update_sync_status_batch(db_sync_updates)

    # Execute Album Reconciliations for Conflicted Assets (Pets/etc untouched)
    if not dry_run:
        if album_removals["static"] and static_album:
            client.remove_assets_from_album(static_album["id"], album_removals["static"])
        if album_removals["dynamic"] and dynamic_album:
            client.remove_assets_from_album(dynamic_album["id"], album_removals["dynamic"])
        if album_additions["review"]:
            if not review_album:
                review_album = client.create_album(album_name_map["review"])
            client.add_assets_to_album(review_album["id"], album_additions["review"])

    # Output Summary
    print("🔄 Synchronization Summary:")
    if conflicts_resolved:
        print(f"\n   ⚠️  Resolved {len(conflicts_resolved)} CONFLICTED video(s) ➔ [REVIEW] (enforced single album):")
        for aid, fn, albs in conflicts_resolved[:10]:
            print(f"       - {fn} ({aid[:8]}...) was in albums: {', '.join(albs)} ➔ moved to [REVIEW]")
        if len(conflicts_resolved) > 10:
            print(f"       ... and {len(conflicts_resolved) - 10} more conflicted video(s)")

    total_reclassified = sum(len(v) for v in changes.values())
    if total_reclassified > 0:
        for ch_key, items in changes.items():
            fr, to = ch_key.split("_to_")
            print(f"\n   • Reclassified {len(items):3d} videos: [{fr.upper()}] ➔ [{to.upper()}]")
            for aid, fn, _ in items[:5]:
                print(f"       - {fn} ({aid[:8]}...)")
            if len(items) > 5:
                print(f"       ... and {len(items) - 5} more")

    if album_removals["static"] or album_removals["dynamic"] or album_additions["review"]:
        print("\n   📁 Reconciled Immich Albums to Match Decisions:")
        if album_removals["static"]:
            print(f"       - Removed {len(album_removals['static'])} asset(s) from '{album_name_map['static']}'")
        if album_removals["dynamic"]:
            print(f"       - Removed {len(album_removals['dynamic'])} asset(s) from '{album_name_map['dynamic']}'")
        if album_additions["review"]:
            print(f"       - Added {len(album_additions['review'])} asset(s) to '{album_name_map['review']}'")

    if protected_unsynced_count > 0:
        print(f"\n   🛡️  Preserved {protected_unsynced_count} newly detected local video(s) (pending initial `immich-static sync`).")

    if total_reclassified == 0 and not conflicts_resolved:
        print("\n   ✅ No reclassification changes detected. Local checkpoint matches Immich albums.")

    updated_total = len(db_decision_updates)
    if updated_total > 0 and not dry_run:
        print(f"\n   🎉 Successfully updated {updated_total} record(s) in SQLite checkpoint.")
    print()

    return {
        "status": "ok",
        "conflicts_resolved": len(conflicts_resolved),
        "reclassified": total_reclassified,
        "protected_unsynced": protected_unsynced_count,
        "updated": updated_total,
    }


# Backwards-compatible alias
pull_albums_to_checkpoint = pull_immich_to_checkpoint


def display_storage_stats(
    client: Optional[ImmichClient],
    ckpt: Optional[Checkpoint] = None,
):
    """Calculates and displays a storage breakdown and estimated savings across video albums."""
    print("📊 Calculating video storage and duration metrics...")

    stats: Dict[str, Dict[str, Any]] = {
        "static": {"count": 0, "size_bytes": 0, "duration_s": 0.0},
        "review": {"count": 0, "size_bytes": 0, "duration_s": 0.0},
        "dynamic": {"count": 0, "size_bytes": 0, "duration_s": 0.0},
        "other": {"count": 0, "size_bytes": 0, "duration_s": 0.0},
    }
    extracted_stats = {"count": 0, "size_bytes": 0}

    if client:
        albums = client.get_albums()
        album_map = {a.get("albumName"): a for a in albums if isinstance(a, dict)}

        static_album = album_map.get("[Static] Videos")
        review_album = album_map.get("[Review] Videos")
        dynamic_album = album_map.get("[Dynamic] Videos")
        extracted_album = album_map.get("[Extracted] Photos")

        static_ids = client.get_album_assets(static_album["id"]) if static_album else set()
        review_ids = client.get_album_assets(review_album["id"]) if review_album else set()
        dynamic_ids = client.get_album_assets(dynamic_album["id"]) if dynamic_album else set()
        extracted_ids = client.get_album_assets(extracted_album["id"]) if extracted_album else set()

        videos = client.get_all_video_assets()

        for v in videos:
            aid = v.get("id")
            exif = v.get("exifInfo") or {}
            size_bytes = int(exif.get("fileSizeInByte") or v.get("size") or 0)

            dur_s = 0.0
            raw_dur = v.get("duration")
            if isinstance(raw_dur, (int, float)):
                dur_s = float(raw_dur) / 1000.0 if raw_dur > 0 else 0.0
            elif isinstance(raw_dur, str) and ":" in raw_dur:
                try:
                    parts = [float(p) for p in raw_dur.split(":")]
                    dur_s = sum(p * (60 ** i) for i, p in enumerate(reversed(parts)))
                except Exception:
                    dur_s = 0.0
            elif raw_dur:
                try:
                    dur_s = float(raw_dur) / 1000.0 if float(raw_dur) > 500 else float(raw_dur)
                except Exception:
                    dur_s = 0.0

            ckpt_row = ckpt._cache_by_asset_id.get(aid) if ckpt else None
            ckpt_dec = ckpt_row.get("decision") if ckpt_row else None

            if aid in static_ids or (ckpt_dec == "static" and static_album):
                cat = "static"
            elif aid in review_ids or (ckpt_dec == "review" and review_album):
                cat = "review"
            elif aid in dynamic_ids or (ckpt_dec == "dynamic" and dynamic_album):
                cat = "dynamic"
            else:
                cat = "other"

            stats[cat]["count"] += 1
            stats[cat]["size_bytes"] += size_bytes
            stats[cat]["duration_s"] += dur_s

        if extracted_ids:
            extracted_stats["count"] = len(extracted_ids)
            extracted_stats["size_bytes"] = client.get_assets_total_size(extracted_ids)

    elif ckpt:
        all_rows = ckpt.all_rows()
        for r in all_rows:
            dec = r.get("decision", "other")
            if dec not in stats:
                dec = "other"

            size_bytes = 0
            fn = r.get("filename")
            if fn:
                p = Path(fn)
                if p.is_file():
                    try:
                        size_bytes = p.stat().st_size
                    except Exception:
                        pass

            dur_s = 0.0
            try:
                dur_s = float(r.get("duration_s") or 0.0)
            except (ValueError, TypeError):
                pass

            stats[dec]["count"] += 1
            stats[dec]["size_bytes"] += size_bytes
            stats[dec]["duration_s"] += dur_s

        ext_dir = Path(os.environ.get("EXTRACT_OUTPUT_DIR", "./extracted_frames")).resolve()
        if ext_dir.exists():
            ext_files = [p for p in ext_dir.iterdir() if p.is_file() and p.suffix.lower() in (".jpg", ".jpeg", ".png")]
            extracted_stats["count"] = len(ext_files)
            extracted_stats["size_bytes"] = sum(p.stat().st_size for p in ext_files)

    total_count = sum(s["count"] for s in stats.values())
    total_size = sum(s["size_bytes"] for s in stats.values())
    total_dur = sum(s["duration_s"] for s in stats.values())

    static_size = stats["static"]["size_bytes"]
    static_count = stats["static"]["count"]
    actual_frame_size = extracted_stats["size_bytes"] if extracted_stats["count"] > 0 else (static_count * 350 * 1024)
    potential_savings_bytes = max(0, static_size - actual_frame_size)
    potential_savings_pct = (potential_savings_bytes / static_size * 100) if static_size > 0 else 0.0

    print("\n" + "═" * 72)
    print("               📦 IMMICH VIDEO STORAGE & ALBUM BREAKDOWN")
    print("═" * 72)
    print(f" {'Category / Album':<22} | {'Count':<8} | {'Total Duration':<16} | {'Storage Space':<15}")
    print("─" * 72)

    categories = [
        ("static", "📁 [Static] Videos"),
        ("review", "📁 [Review] Videos"),
        ("dynamic", "📁 [Dynamic] Videos"),
    ]
    if stats["other"]["count"] > 0:
        categories.append(("other", "❓ Other / Errors"))

    for key, label in categories:
        c = stats[key]["count"]
        d = format_duration(stats[key]["duration_s"])
        s = format_bytes(stats[key]["size_bytes"])
        print(f" {label:<22} | {c:<8} | {d:<16} | {s:<15}")

    print("─" * 72)
    print(f" {'TOTAL':<22} | {total_count:<8} | {format_duration(total_dur):<16} | {format_bytes(total_size):<15}")
    print("═" * 72)

    if extracted_stats["count"] > 0:
        print(f" 🖼️  [Extracted] Photos  | {extracted_stats['count']:<8} | {'—':<16} | {format_bytes(extracted_stats['size_bytes']):<15}")
        print("─" * 72)

    if static_count > 0 and static_size > 0:
        print("\n💡 Storage Optimization Potential:")
        print(f"   • Static videos storage       : {format_bytes(static_size)} ({static_count} videos)")
        if extracted_stats["count"] > 0:
            print(f"   • Extracted still frames size : {format_bytes(extracted_stats['size_bytes'])} ({extracted_stats['count']} photos)")
        else:
            print(f"   • Extracted still frames size : ~{format_bytes(actual_frame_size)}")
        print(f"   • Estimated space savings     : {format_bytes(potential_savings_bytes)} ({potential_savings_pct:.1f}% reduction)")
    print()


def upload_extracted_frames(client: ImmichClient, output_dir: Path, dry_run: bool = False):
    """Uploads local extracted frames in output_dir to Immich and assigns tag & album."""
    if not output_dir.exists():
        print(f"⚠️  Extracted frames directory not found: {output_dir}")
        return

    images = sorted([p for p in output_dir.iterdir() if p.is_file() and p.suffix.lower() in (".jpg", ".jpeg", ".png")])
    if not images:
        print(f"⚠️  No images found in {output_dir} to upload.")
        return

    tag_name = os.environ.get("TAG_EXTRACTED", "video:extracted")
    if dry_run:
        print(f"🔍 [DRY-RUN] Would upload {len(images)} frames from {output_dir} and tag as '{tag_name}'")
        return

    print(f"☁️  Uploading {len(images)} extracted frames to Immich...")
    tags = client.get_tags()
    extracted_tag = next((t for t in tags if t.get("name") == tag_name), None)
    if not extracted_tag:
        extracted_tag = client.create_tag(tag_name)
    tag_id = extracted_tag["id"]

    uploaded_ids = []
    for img_path in images:
        img_created_at = None
        try:
            from PIL import Image
            from immich_static.exif import parse_iso_datetime
            with Image.open(img_path) as im:
                exif = im.getexif()
                if exif:
                    dto = exif.get_ifd(0x8769).get(36867) or exif.get(306)
                    if dto:
                        _, _, dt_obj = parse_iso_datetime(str(dto))
                        if dt_obj and dt_obj.year > 1971:
                            img_created_at = dt_obj.timestamp()
        except Exception:
            pass

        if not img_created_at:
            mtime = img_path.stat().st_mtime
            if mtime > 31536000:
                img_created_at = mtime

        res = client.upload_asset(img_path, created_at=img_created_at)
        if res and "id" in res:
            aid = res["id"]
            status_str = res.get("status", "created")
            uploaded_ids.append(aid)
            print(f"   ✅ {img_path.name} → {aid} ({status_str})")
        else:
            print(f"   ⚠️  Upload returned unexpected response for {img_path.name}")

    if uploaded_ids:
        client.tag_assets(tag_id, uploaded_ids)
        print(f"✅ Uploaded and tagged with '{tag_name}' ({len(uploaded_ids)} items)")

        album_name = "[Extracted] Photos"
        albums = client.get_albums()
        target_album = next((a for a in albums if a.get("albumName") == album_name), None)
        if not target_album:
            target_album = client.create_album(album_name)
        album_id = target_album["id"]
        client.add_assets_to_album(album_id, uploaded_ids)
        print(f"📁 Added {len(uploaded_ids)} images to Album '{album_name}'")

        album_asset_ids = client.get_album_assets(album_id)
        all_to_tag = list(set(uploaded_ids) | album_asset_ids)
        client.tag_assets(tag_id, all_to_tag)
        print(f"🏷  Ensured tag '{tag_name}' on all {len(all_to_tag)} assets in '{album_name}'")


def _get_client_and_ckpt(args: Any, require_ckpt: bool = True, require_client: bool = True) -> Tuple[Optional[ImmichClient], Optional[Checkpoint]]:
    api_url = getattr(args, "api_url", None) or os.environ.get("IMMICH_API_URL")
    api_key = getattr(args, "api_key", None) or os.environ.get("IMMICH_API_KEY")
    db_path_str = getattr(args, "db_path", None) or os.environ.get("DB_PATH", "./" + CHECKPOINT_FILENAME)
    db_path = Path(db_path_str).resolve()

    ckpt = None
    if db_path.exists():
        ckpt = Checkpoint(db_path)
    elif require_ckpt:
        print(f"❌ Error: Checkpoint database not found at {db_path}")
        print("   Run `immich-static detect` first to analyze your video library.")
        sys.exit(1)

    client = None
    if api_url and api_key:
        client = ImmichClient(api_url, api_key)
        try:
            ver = client.ping()
            print(f"🌐 Connected to Immich Server (v{ver.get('major', '')}.{ver.get('minor', '')}.{ver.get('patch', '')})")
        except Exception as e:
            if require_client:
                print(f"❌ Failed to connect to Immich server at {api_url}: {e}")
                sys.exit(1)
            else:
                print(f"⚠️  Immich server connection failed ({e}), proceeding with local data only.")
                client = None
    elif require_client:
        print("❌ Error: Missing Immich API configuration.")
        print("   Provide --api-url and --api-key or set IMMICH_API_URL and IMMICH_API_KEY in .env")
        sys.exit(1)

    return client, ckpt


def run_sync(args: Any):
    """Executes the `immich-static sync` command."""
    client, ckpt = _get_client_and_ckpt(args, require_ckpt=True, require_client=True)
    dry_run = getattr(args, "dry_run", False)
    sync_albums = not getattr(args, "no_albums", False)
    include_dynamic = getattr(args, "include_dynamic", True)

    if dry_run:
        print("🔎 Running in DRY-RUN mode. No write changes will be made.\n")

    if getattr(args, "cleanup_tags", False):
        cleanup_legacy_tags(client)

    sync_immich(
        client=client,
        ckpt=ckpt,
        dry_run=dry_run,
        sync_albums=sync_albums,
        include_dynamic=include_dynamic,
        prune=getattr(args, "prune", False),
    )
    display_storage_stats(client=client, ckpt=ckpt)

    if (getattr(args, "upload_extracted", False) or getattr(args, "upload", False)) and client:
        ext_dir = Path(os.environ.get("EXTRACT_OUTPUT_DIR", "./extracted_frames")).resolve()
        upload_extracted_frames(client, ext_dir, dry_run=dry_run)

    print("✨ Complete!")


def run_pull(args: Any):
    """Executes the `immich-static pull` command."""
    client, ckpt = _get_client_and_ckpt(args, require_ckpt=True, require_client=True)
    dry_run = getattr(args, "dry_run", False)

    if dry_run:
        print("🔎 Running in DRY-RUN mode. No write changes will be made.\n")

    pull_albums_to_checkpoint(
        client=client,
        ckpt=ckpt,
        dry_run=dry_run,
    )
    print("✨ Complete!")


def run_stats(args: Any):
    """Executes the `immich-static stats` command."""
    client, ckpt = _get_client_and_ckpt(args, require_ckpt=False, require_client=False)
    display_storage_stats(client=client, ckpt=ckpt)


def run_restore(args: Any):
    """Executes the `immich-static restore` command."""
    _, ckpt = _get_client_and_ckpt(args, require_ckpt=True, require_client=False)
    sensitivity = getattr(args, "sensitivity", "medium") or "medium"
    restore_checkpoint_decisions(ckpt, sensitivity=sensitivity)
    display_storage_stats(client=None, ckpt=ckpt)
    print("✨ Complete!")
