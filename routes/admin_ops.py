import json
import os
from urllib.parse import quote

from flask import Blueprint, jsonify, request

from models.event import get_event, update_event_sync
from routes.events import _load_event_face_map, _start_background_indexing
from services.search_service import invalidate_event_cache
from services.storage_service import clear_event_media_cache, get_storage_analytics
from services.takedown_service import (
    create_takedown_request,
    get_takedown_request,
    has_pending_takedown,
    list_takedown_requests,
    update_takedown_status,
)
from utils.auth_utils import create_photo_token, require_admin, verify_photo_token
from utils.file_utils import allowed_file, safe_replace
from utils.index_progress import get_event_lock
from utils.path_utils import get_safe_event_dir, get_safe_event_file, validate_event_id
from utils.rate_limit import rate_limit

admin_ops_bp = Blueprint("admin_ops", __name__)


# =====================================================
# Storage Analytics (Admin Only)
# =====================================================

@admin_ops_bp.route("/api/admin/storage", methods=["GET"])
@require_admin
def storage_overview():
    analytics = get_storage_analytics()
    return jsonify({
        "success": True,
        "storage": analytics,
    }), 200


@admin_ops_bp.route("/api/admin/storage/<event_id>/clear-cache", methods=["POST"])
@require_admin
def clear_cache(event_id):
    try:
        safe_id = validate_event_id(event_id)
    except ValueError:
        return jsonify({"success": False, "message": "Invalid event ID."}), 400

    freed = clear_event_media_cache(safe_id)
    return jsonify({
        "success": True,
        "freed_bytes": freed,
        "storage": get_storage_analytics(),
    }), 200


# =====================================================
# Public Student Photo Removal / Takedown Request
# =====================================================

@admin_ops_bp.route("/api/takedown-requests", methods=["POST"])
@rate_limit(limit=5, window_seconds=600, scope="takedown_submit")
def submit_takedown():
    data = request.get_json(silent=True) or {}
    raw_event_id = str(data.get("event_id", "")).strip()
    raw_filename = str(data.get("filename", "")).strip()
    photo_token = str(data.get("token", "")).strip()
    requester_name = str(data.get("requester_name", "")).strip()
    requester_email = str(data.get("requester_email", "")).strip()
    reason = str(data.get("reason", "")).strip()

    if not raw_event_id or not raw_filename:
        return jsonify({
            "success": False,
            "message": "Event ID and filename are required.",
        }), 400

    try:
        safe_id = validate_event_id(raw_event_id)
        _, safe_name = get_safe_event_file(safe_id, raw_filename)
    except ValueError:
        return jsonify({"success": False, "message": "Invalid photo reference."}), 400

    if not verify_photo_token(photo_token, safe_id, safe_name):
        return jsonify({
            "success": False,
            "message": "Valid photo match token is required to request removal.",
        }), 403

    event = get_event(safe_id)
    if not event:
        return jsonify({"success": False, "message": "Event not found."}), 404

    if has_pending_takedown(safe_id, safe_name):
        return jsonify({
            "success": True,
            "message": "A removal request for this photo is already pending admin review.",
        }), 200

    record = create_takedown_request(
        event_id=safe_id,
        event_name=str(event.get("name", "")),
        filename=safe_name,
        requester_name=requester_name,
        requester_email=requester_email,
        reason=reason or "Student requested removal",
    )

    return jsonify({
        "success": True,
        "message": "Removal request submitted for administrator review.",
        "request": record,
    }), 201


# =====================================================
# Admin Takedown Moderation Queue
# =====================================================

@admin_ops_bp.route("/api/admin/takedown-requests", methods=["GET"])
@require_admin
def get_takedowns():
    status = request.args.get("status")
    items = list_takedown_requests(status=status if status in ("pending", "approved", "rejected") else None)

    enriched = []
    for item in items:
        ev_id = item.get("event_id", "")
        fname = item.get("filename", "")
        thumb_url = None
        if ev_id and fname:
            try:
                images_dir, safe_name = get_safe_event_file(ev_id, fname)
                if os.path.isfile(os.path.join(images_dir, safe_name)):
                    token = create_photo_token(ev_id, safe_name)
                    thumb_url = f"/images/{ev_id}/{quote(safe_name)}?variant=thumb&token={quote(token)}"
            except ValueError:
                pass
        enriched.append({**item, "thumb_url": thumb_url})

    return jsonify({
        "success": True,
        "requests": enriched,
    }), 200


@admin_ops_bp.route("/api/admin/takedown-requests/<request_id>/approve", methods=["POST"])
@require_admin
def approve_takedown(request_id):
    req = get_takedown_request(request_id)
    if not req:
        return jsonify({"success": False, "message": "Request not found."}), 404

    ev_id = req["event_id"]
    fname = req["filename"]
    reindexing = False

    try:
        safe_id = validate_event_id(ev_id)
        images_dir, safe_name = get_safe_event_file(safe_id, fname)
    except ValueError:
        updated = update_takedown_status(request_id, "approved")
        return jsonify({"success": True, "request": updated, "reindexing": False}), 200

    lock = get_event_lock(safe_id)
    if not lock.acquire(blocking=False):
        return jsonify({
            "success": False,
            "message": "Event is currently syncing or indexing. Try again shortly.",
        }), 409

    deleted_had_faces = False
    try:
        face_counts, _indexed_files, _has_manifest = _load_event_face_map(safe_id)
        img_path = os.path.join(images_dir, safe_name)
        if os.path.isfile(img_path):
            os.remove(img_path)
            if face_counts.get(safe_name, 0) > 0:
                deleted_had_faces = True

        thumbs_dir = get_safe_event_dir(safe_id, "thumbs")
        thumb_path = os.path.join(thumbs_dir, f"{safe_name}.webp")
        if os.path.isfile(thumb_path):
            os.remove(thumb_path)

        previews_dir = get_safe_event_dir(safe_id, "previews")
        if os.path.isdir(previews_dir):
            suffix = f"_{safe_name}.webp"
            for pfile in os.listdir(previews_dir):
                if pfile.endswith(suffix):
                    try:
                        os.remove(os.path.join(previews_dir, pfile))
                    except OSError:
                        pass

        manifest_path = os.path.join(get_safe_event_dir(safe_id, "index"), "indexed_files.json")
        if os.path.isfile(manifest_path):
            try:
                with open(manifest_path, "r", encoding="utf-8") as f:
                    manifest = json.load(f)
                if isinstance(manifest, dict):
                    manifest.pop(safe_name, None)
                    tmp = f"{manifest_path}.tmp"
                    with open(tmp, "w", encoding="utf-8") as f:
                        json.dump(manifest, f, indent=2)
                    safe_replace(tmp, manifest_path)
            except Exception:
                pass

        remaining = sum(
            1
            for f in os.listdir(images_dir)
            if os.path.isfile(os.path.join(images_dir, f)) and allowed_file(f)
        )
        ev = get_event(safe_id)
        if ev:
            update_event_sync(safe_id, remaining, ev.get("status", "Ready"))
    finally:
        lock.release()

    if deleted_had_faces:
        invalidate_event_cache(safe_id)
        reindexing = _start_background_indexing(safe_id)

    updated = update_takedown_status(request_id, "approved")
    return jsonify({
        "success": True,
        "message": "Photo deleted and request approved.",
        "request": updated,
        "reindexing": reindexing,
    }), 200


@admin_ops_bp.route("/api/admin/takedown-requests/<request_id>/reject", methods=["POST"])
@require_admin
def reject_takedown(request_id):
    req = get_takedown_request(request_id)
    if not req:
        return jsonify({"success": False, "message": "Request not found."}), 404

    updated = update_takedown_status(request_id, "rejected")
    return jsonify({
        "success": True,
        "message": "Removal request dismissed.",
        "request": updated,
    }), 200
