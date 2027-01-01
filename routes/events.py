import hmac
import json
import os
import shutil
import threading
import uuid
from urllib.parse import quote

from flask import Blueprint, jsonify, request

from models.event import (
    create_event,
    delete_event,
    get_event,
    get_events,
    update_event,
    update_event_drive_folder,
    update_event_face_count,
    update_event_sync,
)
from services.cluster_service import (
    cluster_event_faces,
    get_event_people,
    rename_event_person,
)
from services.google_drive_service import sync_drive_folder
from services.image_pipeline import ensure_thumbnail
from services.index_service import build_event_index
from services.oauth_token_service import load_google_credentials
from services.search_service import invalidate_event_cache
from services.settings_service import get_settings
from utils.auth_utils import (
    create_event_access_token,
    create_photo_token,
    is_admin_authenticated,
    require_admin,
)
from utils.file_utils import allowed_file, safe_replace
from utils.index_progress import (
    get_event_lock,
    get_index_progress,
    start_index_progress,
)
from utils.path_utils import get_safe_event_dir, validate_event_id
from utils.rate_limit import rate_limit
from utils.sync_progress import get_sync_progress

events_bp = Blueprint(
    "events",
    __name__,
    url_prefix="/api/events",
)


def _start_background_indexing(
    event_id: str,
    force_rebuild: bool = False,
    reindex_mode: str = "incremental",
    target_filenames: list[str] | None = None,
) -> bool:
    """
    Launches face indexing in a background daemon thread protected by a per-event lock.
    Returns False if an indexing/sync job is already running for this event.
    """
    lock = get_event_lock(event_id)
    if not lock.acquire(blocking=False):
        return False

    event = get_event(event_id)
    photo_count = int(event.get("photo_count", 0)) if event else 0
    prev_faces = int(event.get("face_count", 0)) if event else 0

    update_event_face_count(event_id=event_id, face_count=prev_faces, status="Indexing")
    start_index_progress(event_id, photo_count)

    def _worker():
        try:
            index, _ = build_event_index(
                event_id,
                force_rebuild=force_rebuild,
                reindex_mode=reindex_mode,
                target_filenames=target_filenames,
            )
            update_event_face_count(
                event_id=event_id,
                face_count=index.ntotal,
                status="Ready",
            )
        except Exception:
            update_event_face_count(
                event_id=event_id,
                face_count=prev_faces,
                status="Error",
            )
        finally:
            lock.release()

    thread = threading.Thread(target=_worker, daemon=True)
    thread.start()
    return True


# =====================================================
# List Events (public sees only Ready + indexed events; admin sees all)
# =====================================================

def _public_event_projection(ev: dict) -> dict:
    return {
        "id": ev["id"],
        "name": ev["name"],
        "date": ev["date"],
        "status": ev["status"],
        "photo_count": ev.get("photo_count", 0),
        "face_count": ev.get("face_count", 0),
        "pin_required": bool(ev.get("access_pin")),
        "watermark_enabled": bool(ev.get("watermark_enabled", False)),
        "allow_download": bool(ev.get("allow_download", True)),
    }


@events_bp.route("", methods=["GET"])
def list_events():
    events = get_events()

    if not is_admin_authenticated():
        public_events = [
            _public_event_projection(ev)
            for ev in events
            if ev.get("status") in ("Ready", "Indexing")
            and int(ev.get("face_count", 0)) > 0
        ]
        return jsonify({
            "success": True,
            "events": public_events,
        }), 200

    return jsonify({
        "success": True,
        "events": events,
    }), 200


# =====================================================
# Get Single Event
# =====================================================

@events_bp.route("/<event_id>", methods=["GET"])
def get_event_route(event_id):
    try:
        safe_id = validate_event_id(event_id)
    except ValueError:
        return jsonify({"success": False, "message": "Invalid event ID."}), 400

    event = get_event(safe_id)
    if not event:
        return jsonify({"success": False, "message": "Event not found."}), 404

    if not is_admin_authenticated():
        if (
            event.get("status") not in ("Ready", "Indexing")
            or int(event.get("face_count", 0)) <= 0
        ):
            return jsonify({"success": False, "message": "Event not found."}), 404
        return jsonify({
            "success": True,
            "event": _public_event_projection(event),
        }), 200

    return jsonify({"success": True, "event": event}), 200


# =====================================================
# Verify Event PIN (Public)
# =====================================================

@events_bp.route("/<event_id>/verify-pin", methods=["POST"])
@rate_limit(
    limit=10,
    window_seconds=300,
    scope="event_pin",
    key_suffix_fn=lambda event_id: str(event_id),
)
def verify_event_pin(event_id):
    try:
        safe_id = validate_event_id(event_id)
    except ValueError:
        return jsonify({"success": False, "message": "Invalid event ID."}), 400

    event = get_event(safe_id)
    if not event:
        return jsonify({"success": False, "message": "Event not found."}), 404

    expected_pin = (event.get("access_pin") or "").strip()
    if not expected_pin:
        return jsonify({
            "success": True,
            "pin_required": False,
            "access_token": None,
        }), 200

    data = request.get_json(silent=True) or {}
    provided_pin = str(data.get("pin", "")).strip()

    if not provided_pin or not hmac.compare_digest(provided_pin, expected_pin):
        return jsonify({
            "success": False,
            "message": "Incorrect event PIN. Please try again.",
        }), 403

    token = create_event_access_token(safe_id, expected_pin)
    return jsonify({
        "success": True,
        "pin_required": True,
        "access_token": token,
    }), 200


# =====================================================
# Get Event Photos (Admin Only)
# =====================================================

def _load_event_face_map(event_id: str) -> tuple[dict[str, int], set[str], bool]:
    """
    Reads index/metadata.json and index/indexed_files.json for an event.
    Returns (face_counts_by_filename, indexed_filenames_set, has_manifest).
    """
    index_folder = get_safe_event_dir(event_id, "index")
    metadata_path = os.path.join(index_folder, "metadata.json")
    manifest_path = os.path.join(index_folder, "indexed_files.json")

    face_counts: dict[str, int] = {}
    indexed_files: set[str] = set()
    has_manifest = os.path.isfile(manifest_path)

    if os.path.isfile(metadata_path):
        try:
            with open(metadata_path, "r", encoding="utf-8") as f:
                metadata = json.load(f)
            if isinstance(metadata, list):
                for item in metadata:
                    fname = item.get("filename")
                    if fname:
                        face_counts[fname] = face_counts.get(fname, 0) + 1
                        indexed_files.add(fname)
        except Exception:
            pass

    if has_manifest:
        try:
            with open(manifest_path, "r", encoding="utf-8") as f:
                manifest = json.load(f)
            if isinstance(manifest, dict):
                indexed_files.update(manifest.keys())
        except Exception:
            has_manifest = False

    return face_counts, indexed_files, has_manifest


@events_bp.route("/<event_id>/photos", methods=["GET"])
@require_admin
def list_event_photos(event_id):
    try:
        safe_id = validate_event_id(event_id)
    except ValueError:
        return jsonify({"success": False, "message": "Invalid event ID."}), 400

    event = get_event(safe_id)
    if not event:
        return jsonify({"success": False, "message": "Event not found."}), 404

    image_folder = get_safe_event_dir(safe_id, "images")
    if not os.path.exists(image_folder):
        return jsonify({
            "success": True,
            "event_id": safe_id,
            "photos": [],
            "total": 0,
            "summary": {
                "total": 0,
                "indexed": 0,
                "with_faces": 0,
                "without_faces": 0,
                "unindexed": 0,
            },
        }), 200

    face_counts, indexed_files, has_manifest = _load_event_face_map(safe_id)
    # Only treat all files as legacy-scanned when indexed_files.json truly does not exist
    # (older indexes built before manifest tracking existed).
    has_legacy_index = (not has_manifest) and bool(face_counts)

    photos = []
    indexed_count = 0
    with_faces_count = 0
    without_faces_count = 0
    unindexed_count = 0

    for filename in sorted(os.listdir(image_folder)):
        file_path = os.path.join(image_folder, filename)
        if not os.path.isfile(file_path) or not allowed_file(filename):
            continue

        faces = face_counts.get(filename, 0)
        is_indexed = (filename in indexed_files) or has_legacy_index
        if is_indexed:
            indexed_count += 1
            if faces > 0:
                with_faces_count += 1
            else:
                without_faces_count += 1
        else:
            unindexed_count += 1

        token = create_photo_token(safe_id, filename)
        quoted_name = quote(filename)
        quoted_token = quote(token)
        photos.append({
            "filename": filename,
            "url": f"/images/{safe_id}/{quoted_name}?token={quoted_token}",
            "thumb_url": f"/images/{safe_id}/{quoted_name}?variant=thumb&token={quoted_token}",
            "preview_url": f"/images/{safe_id}/{quoted_name}?variant=preview&token={quoted_token}",
            "token": token,
            "size": os.path.getsize(file_path),
            "face_count": faces,
            "indexed": is_indexed,
        })

    return jsonify({
        "success": True,
        "event_id": safe_id,
        "photos": photos,
        "total": len(photos),
        "summary": {
            "total": len(photos),
            "indexed": indexed_count,
            "with_faces": with_faces_count,
            "without_faces": without_faces_count,
            "unindexed": unindexed_count,
        },
    }), 200


# =====================================================
# Delete Event Photos (Specific Filenames OR All Unfaced)
# =====================================================

@events_bp.route("/<event_id>/photos", methods=["DELETE"])
@require_admin
def delete_event_photos(event_id):
    try:
        safe_id = validate_event_id(event_id)
    except ValueError:
        return jsonify({"success": False, "message": "Invalid event ID."}), 400

    event = get_event(safe_id)
    if not event:
        return jsonify({"success": False, "message": "Event not found."}), 404

    data = request.get_json(silent=True) or {}
    mode = str(data.get("mode", "")).strip().lower()
    raw_filenames = data.get("filenames")

    lock = get_event_lock(safe_id)
    if not lock.acquire(blocking=False):
        return jsonify({
            "success": False,
            "message": "Event is currently syncing or indexing. Try again once finished.",
        }), 409

    deleted_files: list[str] = []
    deleted_had_faces = False

    try:
        image_folder = get_safe_event_dir(safe_id, "images")
        thumbs_folder = get_safe_event_dir(safe_id, "thumbs")
        previews_folder = get_safe_event_dir(safe_id, "previews")
        index_folder = get_safe_event_dir(safe_id, "index")

        if not os.path.isdir(image_folder):
            return jsonify({
                "success": True,
                "deleted": 0,
                "event": event,
            }), 200

        face_counts, indexed_files, has_manifest = _load_event_face_map(safe_id)
        has_legacy_index = (not has_manifest) and bool(face_counts)

        if mode == "unfaced":
            targets = [
                fname
                for fname in os.listdir(image_folder)
                if os.path.isfile(os.path.join(image_folder, fname))
                and allowed_file(fname)
                and ((fname in indexed_files) or has_legacy_index)
                and face_counts.get(fname, 0) == 0
            ]
        elif isinstance(raw_filenames, list) and raw_filenames:
            targets = [os.path.basename(str(f)) for f in raw_filenames if f]
        else:
            return jsonify({
                "success": False,
                "message": "Provide mode='unfaced' or a non-empty filenames list.",
            }), 400

        for fname in targets:
            if not fname or fname in (".", ".."):
                continue
            img_path = os.path.join(image_folder, fname)
            if not os.path.isfile(img_path):
                continue

            os.remove(img_path)
            deleted_files.append(fname)
            if face_counts.get(fname, 0) > 0:
                deleted_had_faces = True

            # Remove cached thumbnail
            thumb_path = os.path.join(thumbs_folder, f"{fname}.webp")
            if os.path.isfile(thumb_path):
                try:
                    os.remove(thumb_path)
                except OSError:
                    pass

            # Remove cached previews (clean or watermarked)
            if os.path.isdir(previews_folder):
                suffix = f"_{fname}.webp"
                for pfile in os.listdir(previews_folder):
                    if pfile.endswith(suffix):
                        try:
                            os.remove(os.path.join(previews_folder, pfile))
                        except OSError:
                            pass

        # Prune deleted filenames from indexed_files.json manifest
        manifest_path = os.path.join(index_folder, "indexed_files.json")
        if deleted_files and os.path.isfile(manifest_path):
            try:
                with open(manifest_path, "r", encoding="utf-8") as f:
                    manifest = json.load(f)
                if isinstance(manifest, dict):
                    for fname in deleted_files:
                        manifest.pop(fname, None)
                    tmp = f"{manifest_path}.tmp"
                    with open(tmp, "w", encoding="utf-8") as f:
                        json.dump(manifest, f, indent=2)
                    safe_replace(tmp, manifest_path)
            except Exception:
                pass

        remaining_count = sum(
            1
            for fname in os.listdir(image_folder)
            if os.path.isfile(os.path.join(image_folder, fname))
            and allowed_file(fname)
        )
        update_event_sync(
            event_id=safe_id,
            photo_count=remaining_count,
            status=event.get("status", "Ready"),
        )
    finally:
        lock.release()

    # If any deleted photo had indexed faces, refresh the FAISS index in background
    reindexing = False
    if deleted_had_faces:
        invalidate_event_cache(safe_id)
        reindexing = _start_background_indexing(safe_id)

    updated_event = get_event(safe_id)
    return jsonify({
        "success": True,
        "deleted": len(deleted_files),
        "reindexing": reindexing,
        "event": updated_event,
    }), 200


# =====================================================
# Create Event (Admin Only)
# =====================================================

@events_bp.route("", methods=["POST"])
@require_admin
def create_event_route():
    data = request.get_json(silent=True) or {}
    name = str(data.get("name", "")).strip()
    date = str(data.get("date", "")).strip()
    drive_folder = data.get("driveFolder") or {}

    if not name:
        return jsonify({"success": False, "message": "Event name is required."}), 400
    if not date:
        return jsonify({"success": False, "message": "Event date is required."}), 400

    event_id = str(uuid.uuid4())
    create_event(
        event_id=event_id,
        name=name,
        date=date,
        drive_folder_id=drive_folder.get("id"),
        drive_folder_name=drive_folder.get("name"),
        access_pin=data.get("access_pin"),
        watermark_enabled=bool(data.get("watermark_enabled", False)),
        watermark_text=str(data.get("watermark_text") or ""),
        allow_download=bool(data.get("allow_download", True)),
    )

    event = get_event(event_id)
    return jsonify({"success": True, "event": event}), 201


# =====================================================
# Edit Event (Admin Only)
# =====================================================

@events_bp.route("/<event_id>", methods=["PUT"])
@require_admin
def update_event_route(event_id):
    try:
        safe_id = validate_event_id(event_id)
    except ValueError:
        return jsonify({"success": False, "message": "Invalid event ID."}), 400

    event = get_event(safe_id)
    if not event:
        return jsonify({"success": False, "message": "Event not found."}), 404

    data = request.get_json(silent=True) or {}
    name = str(data.get("name", "")).strip()
    date = str(data.get("date", "")).strip()

    if not name:
        return jsonify({"success": False, "message": "Event name is required."}), 400
    if not date:
        return jsonify({"success": False, "message": "Event date is required."}), 400

    update_kwargs = {}
    if "access_pin" in data:
        update_kwargs["access_pin"] = data.get("access_pin")
    if "watermark_enabled" in data:
        update_kwargs["watermark_enabled"] = bool(data.get("watermark_enabled"))
    if "watermark_text" in data:
        update_kwargs["watermark_text"] = str(data.get("watermark_text") or "")
    if "allow_download" in data:
        update_kwargs["allow_download"] = bool(data.get("allow_download"))

    update_event(event_id=safe_id, name=name, date=date, **update_kwargs)
    updated_event = get_event(safe_id)

    return jsonify({
        "success": True,
        "message": "Event updated successfully.",
        "event": updated_event,
    }), 200


# =====================================================
# Connect / Change Google Drive Folder (Admin Only)
# =====================================================

@events_bp.route("/<event_id>/drive-folder", methods=["POST"])
@require_admin
def connect_drive_folder(event_id):
    try:
        safe_id = validate_event_id(event_id)
    except ValueError:
        return jsonify({"success": False, "message": "Invalid event ID."}), 400

    event = get_event(safe_id)
    if not event:
        return jsonify({"success": False, "message": "Event not found."}), 404

    credentials = load_google_credentials()
    if not credentials:
        return jsonify({
            "success": False,
            "message": "Google Drive is not connected.",
        }), 401

    data = request.get_json(silent=True) or {}
    folder_id = data.get("folder_id")
    folder_name = data.get("folder_name")

    if not folder_id:
        return jsonify({"success": False, "message": "Drive folder ID is required."}), 400
    if not folder_name:
        return jsonify({"success": False, "message": "Drive folder name is required."}), 400

    update_event_drive_folder(
        event_id=safe_id,
        drive_folder_id=folder_id,
        drive_folder_name=folder_name,
    )

    updated_event = get_event(safe_id)
    return jsonify({
        "success": True,
        "message": "Google Drive folder connected successfully.",
        "event": updated_event,
    }), 200


# =====================================================
# Delete Event (Admin Only, Safe Path Validation)
# =====================================================

@events_bp.route("/<event_id>", methods=["DELETE"])
@require_admin
def delete_event_route(event_id):
    try:
        safe_id = validate_event_id(event_id)
    except ValueError:
        return jsonify({"success": False, "message": "Invalid event ID."}), 400

    event = get_event(safe_id)
    if not event:
        return jsonify({"success": False, "message": "Event not found."}), 404

    lock = get_event_lock(safe_id)
    if not lock.acquire(blocking=False):
        return jsonify({
            "success": False,
            "message": "Event is currently syncing or indexing. Try again once finished.",
        }), 409

    try:
        event_folder = get_safe_event_dir(safe_id)
        if os.path.exists(event_folder):
            shutil.rmtree(event_folder)

        invalidate_event_cache(safe_id)
        delete_event(safe_id)

        return jsonify({
            "success": True,
            "message": "Event and all associated data deleted successfully.",
        }), 200
    except Exception as exc:
        return jsonify({
            "success": False,
            "message": "Failed to delete event.",
            "error": str(exc),
        }), 500
    finally:
        lock.release()


# =====================================================
# Sync Event Photos (Admin Only, Locked, Optional Auto-Index)
# =====================================================

@events_bp.route("/<event_id>/sync", methods=["POST"])
@require_admin
def sync_event(event_id):
    try:
        safe_id = validate_event_id(event_id)
    except ValueError:
        return jsonify({"success": False, "message": "Invalid event ID."}), 400

    event = get_event(safe_id)
    if not event:
        return jsonify({"success": False, "message": "Event not found."}), 404

    folder_id = event.get("drive_folder_id")
    if not folder_id:
        return jsonify({
            "success": False,
            "message": "No Google Drive folder connected to this event.",
        }), 400

    credentials = load_google_credentials()
    if not credentials:
        return jsonify({
            "success": False,
            "message": "Google Drive is not connected.",
        }), 401

    lock = get_event_lock(safe_id)
    if not lock.acquire(blocking=False):
        return jsonify({
            "success": False,
            "message": "Another sync or indexing job is already running for this event.",
        }), 409

    prev_photo_count = event.get("photo_count", 0)
    update_event_sync(
        event_id=safe_id,
        photo_count=prev_photo_count,
        status="Syncing",
    )

    def _sync_worker():
        photo_count = 0
        try:
            image_folder = get_safe_event_dir(safe_id, "images")
            result = sync_drive_folder(
                token_data=credentials,
                folder_id=folder_id,
                destination_folder=image_folder,
                event_id=safe_id,
            )
            photo_count = result.get("photo_count", 0)
            update_event_sync(event_id=safe_id, photo_count=photo_count, status="Ready")
        except Exception as exc:
            print(f"[sync] Background Drive sync failed for {safe_id}: {exc}")
            update_event_sync(
                event_id=safe_id,
                photo_count=prev_photo_count,
                status="Error",
            )
            lock.release()
            return

        lock.release()

        # Respect Settings -> indexAfterSync / autoIndex toggles
        try:
            cfg = get_settings()
            should_auto_index = bool(
                cfg["events"].get("indexAfterSync")
                or cfg["recognition"].get("autoIndex")
            )
            if should_auto_index and photo_count > 0:
                _start_background_indexing(safe_id)
        except Exception as exc:
            print(f"[sync] Auto-index start failed for {safe_id}: {exc}")

    threading.Thread(target=_sync_worker, daemon=True).start()

    updated_event = get_event(safe_id)
    return jsonify({
        "success": True,
        "message": "Google Drive sync started in the background.",
        "event": updated_event,
    }), 202


# =====================================================
# Get Sync Progress (Admin Only)
# =====================================================

@events_bp.route("/<event_id>/sync-status", methods=["GET"])
@require_admin
def sync_status(event_id):
    try:
        safe_id = validate_event_id(event_id)
    except ValueError:
        return jsonify({"success": False, "message": "Invalid event ID."}), 400

    event = get_event(safe_id)
    if not event:
        return jsonify({"success": False, "message": "Event not found."}), 404

    progress = get_sync_progress(safe_id)
    return jsonify({
        "success": True,
        "event_id": safe_id,
        "progress": progress,
    }), 200


# =====================================================
# Start Face Indexing in Background (Admin Only)
# =====================================================

@events_bp.route("/<event_id>/index", methods=["POST"])
@require_admin
def index_event(event_id):
    try:
        safe_id = validate_event_id(event_id)
    except ValueError:
        return jsonify({"success": False, "message": "Invalid event ID."}), 400

    event = get_event(safe_id)
    if not event:
        return jsonify({"success": False, "message": "Event not found."}), 404

    image_folder = get_safe_event_dir(safe_id, "images")
    if not os.path.exists(image_folder):
        return jsonify({
            "success": False,
            "message": "Event images not found. Sync Google Drive first.",
        }), 400

    data = request.get_json(silent=True) or {}
    force_rebuild = bool(data.get("force", False))
    raw_mode = str(data.get("mode", "incremental")).strip().lower()
    reindex_mode = (
        raw_mode if raw_mode in ("incremental", "unindexed", "unfaced") else "incremental"
    )
    raw_filenames = data.get("filenames")
    target_filenames = (
        [os.path.basename(str(f)) for f in raw_filenames if f]
        if isinstance(raw_filenames, list) and raw_filenames
        else None
    )

    started = _start_background_indexing(
        safe_id,
        force_rebuild=force_rebuild,
        reindex_mode=reindex_mode,
        target_filenames=target_filenames,
    )
    if not started:
        return jsonify({
            "success": False,
            "message": "An indexing or sync job is already running for this event.",
        }), 409

    updated_event = get_event(safe_id)
    return jsonify({
        "success": True,
        "message": "Face indexing started in the background.",
        "event": updated_event,
    }), 202


# =====================================================
# Get Live Face Indexing Progress (Admin Only)
# =====================================================

@events_bp.route("/<event_id>/index-status", methods=["GET"])
@require_admin
def index_status(event_id):
    try:
        safe_id = validate_event_id(event_id)
    except ValueError:
        return jsonify({"success": False, "message": "Invalid event ID."}), 400

    event = get_event(safe_id)
    if not event:
        return jsonify({"success": False, "message": "Event not found."}), 404

    progress = get_index_progress(safe_id)
    if not progress:
        status = event.get("status", "Ready")
        if status not in ("Ready", "Indexing", "Error"):
            status = "Ready"
        total = int(event.get("photo_count", 0))
        progress = {
            "status": status,
            "total": total,
            "completed": total if status == "Ready" else 0,
            "faces_detected": int(event.get("face_count", 0)),
            "current_file": "",
            "percentage": 100 if status == "Ready" and total > 0 else 0,
            "error": None,
        }

    return jsonify({
        "success": True,
        "event_id": safe_id,
        "progress": progress,
    }), 200



# =====================================================
# Direct Bulk Photo Upload (Admin / Photographer)
# =====================================================

@events_bp.route("/<event_id>/upload", methods=["POST"])
@require_admin
def upload_event_photos(event_id):
    try:
        safe_id = validate_event_id(event_id)
    except ValueError:
        return jsonify({"success": False, "message": "Invalid event ID."}), 400

    event = get_event(safe_id)
    if not event:
        return jsonify({"success": False, "message": "Event not found."}), 404

    files = request.files.getlist("photos") or request.files.getlist("files")
    if not files:
        return jsonify({"success": False, "message": "No photo files uploaded."}), 400

    lock = get_event_lock(safe_id)
    if not lock.acquire(blocking=False):
        return jsonify({
            "success": False,
            "message": "Another sync or indexing job is currently running for this event.",
        }), 409

    uploaded = []
    skipped = []
    try:
        image_folder = get_safe_event_dir(safe_id, "images")
        os.makedirs(image_folder, exist_ok=True)

        for file_storage in files:
            raw_name = os.path.basename(str(file_storage.filename or "")).strip()
            if not raw_name or not allowed_file(raw_name):
                if raw_name:
                    skipped.append(raw_name)
                continue

            dest_name = raw_name
            dest_path = os.path.join(image_folder, dest_name)
            if os.path.exists(dest_path):
                stem, ext = os.path.splitext(raw_name)
                dest_name = f"{stem}_{uuid.uuid4().hex[:6]}{ext}"
                dest_path = os.path.join(image_folder, dest_name)

            file_storage.save(dest_path)
            try:
                ensure_thumbnail(safe_id, dest_name)
            except Exception:
                pass
            uploaded.append(dest_name)

        photo_count = sum(
            1
            for fname in os.listdir(image_folder)
            if os.path.isfile(os.path.join(image_folder, fname))
            and allowed_file(fname)
        )
        update_event_sync(event_id=safe_id, photo_count=photo_count, status="Ready")
    finally:
        lock.release()

    auto_started = False
    trigger_index = str(request.form.get("trigger_index", "")).lower() == "true"
    if trigger_index and uploaded:
        try:
            cfg = get_settings()
            if cfg["recognition"].get("autoIndex", True):
                auto_started = _start_background_indexing(safe_id)
        except Exception:
            pass

    updated_event = get_event(safe_id)
    return jsonify({
        "success": True,
        "uploaded": len(uploaded),
        "skipped": len(skipped),
        "auto_indexing": auto_started,
        "event": updated_event,
    }), 200


# =====================================================
# People Clustering & VIP Tagging (Admin Only)
# =====================================================

def _format_people_payload(event_id: str, people: list[dict]) -> list[dict]:
    formatted = []
    for person in people:
        avatar_file = person.get("avatar_file")
        rep = person.get("representative_photo")
        avatar_url = None
        if avatar_file:
            avatar_url = f"/avatars/{event_id}/{quote(avatar_file)}"
        elif rep:
            token = create_photo_token(event_id, rep)
            avatar_url = f"/images/{event_id}/{quote(rep)}?variant=thumb&token={quote(token)}"

        photo_items = []
        for fname in person.get("photos") or []:
            token = create_photo_token(event_id, fname)
            quoted_name = quote(fname)
            quoted_token = quote(token)
            photo_items.append({
                "filename": fname,
                "url": f"/images/{event_id}/{quoted_name}?token={quoted_token}",
                "thumb_url": f"/images/{event_id}/{quoted_name}?variant=thumb&token={quoted_token}",
                "preview_url": f"/images/{event_id}/{quoted_name}?variant=preview&token={quoted_token}",
                "token": token,
            })

        formatted.append({
            "id": person["id"],
            "name": person.get("name", ""),
            "photo_count": len(photo_items),
            "face_count": int(person.get("face_count", len(photo_items))),
            "avatar_url": avatar_url,
            "photos": photo_items,
        })
    return formatted


@events_bp.route("/<event_id>/people", methods=["GET"])
@require_admin
def list_event_people(event_id):
    try:
        safe_id = validate_event_id(event_id)
    except ValueError:
        return jsonify({"success": False, "message": "Invalid event ID."}), 400

    event = get_event(safe_id)
    if not event:
        return jsonify({"success": False, "message": "Event not found."}), 404

    people = get_event_people(safe_id)
    return jsonify({
        "success": True,
        "event_id": safe_id,
        "people": _format_people_payload(safe_id, people),
    }), 200


@events_bp.route("/<event_id>/people/recluster", methods=["POST"])
@require_admin
def recluster_event_people(event_id):
    try:
        safe_id = validate_event_id(event_id)
    except ValueError:
        return jsonify({"success": False, "message": "Invalid event ID."}), 400

    event = get_event(safe_id)
    if not event:
        return jsonify({"success": False, "message": "Event not found."}), 404

    lock = get_event_lock(safe_id)
    if not lock.acquire(blocking=False):
        return jsonify({
            "success": False,
            "message": "Event is currently syncing or indexing. Try again once finished.",
        }), 409

    try:
        data = request.get_json(silent=True) or {}
        threshold = 0.62
        if data.get("threshold") is not None:
            try:
                threshold = max(0.45, min(0.85, float(data["threshold"])))
            except (TypeError, ValueError):
                pass

        people = cluster_event_faces(safe_id, threshold=threshold)
        return jsonify({
            "success": True,
            "event_id": safe_id,
            "people": _format_people_payload(safe_id, people),
        }), 200
    finally:
        lock.release()


@events_bp.route("/<event_id>/people/<person_id>", methods=["PUT"])
@require_admin
def update_event_person(event_id, person_id):
    try:
        safe_id = validate_event_id(event_id)
    except ValueError:
        return jsonify({"success": False, "message": "Invalid event ID."}), 400

    clean_person_id = str(person_id or "").strip()
    if not clean_person_id or not clean_person_id.replace("_", "").isalnum():
        return jsonify({"success": False, "message": "Invalid person ID."}), 400

    data = request.get_json(silent=True) or {}
    name = str(data.get("name", "")).strip()

    updated = rename_event_person(safe_id, clean_person_id, name)
    if not updated:
        return jsonify({"success": False, "message": "Person cluster not found."}), 404

    formatted = _format_people_payload(safe_id, [updated])
    return jsonify({
        "success": True,
        "person": formatted[0] if formatted else updated,
    }), 200
