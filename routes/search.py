import hmac
import os
import uuid
from urllib.parse import quote

from flask import Blueprint, jsonify, request

from models.event import get_event, get_events
from services.runtime_state_service import load_search_session, save_search_session
from services.search_service import search_event, search_events_batch
from services.settings_service import get_face_threshold
from utils.auth_utils import (
    create_photo_token,
    is_admin_authenticated,
    verify_event_access_token,
)
from utils.file_utils import allowed_file
from utils.path_utils import validate_event_id
from utils.rate_limit import rate_limit

search_bp = Blueprint("search", __name__)

UPLOAD_FOLDER = "uploads"
MAX_SELFIE_BYTES = 5 * 1024 * 1024


@search_bp.route("/api/search", methods=["POST"])
@rate_limit(limit=20, window_seconds=60, scope="face_search", skip_if_admin=True)
def search():
    raw_event_id = request.form.get("event_id")
    photo = request.files.get("photo")
    raw_threshold = request.form.get("threshold")
    provided_pin = str(request.form.get("pin", "")).strip()
    access_token = str(request.form.get("access_token", "")).strip()

    if not raw_event_id:
        return jsonify({
            "success": False,
            "error": "Event is required",
        }), 400

    is_all_events = str(raw_event_id).strip().lower() == "all"
    event = None
    event_id = "all"
    searchable_events: list[dict] = []
    skipped_pin_events = 0

    if is_all_events:
        admin = is_admin_authenticated()
        for ev in get_events():
            if (
                ev.get("status") not in ("Ready", "Indexing")
                or int(ev.get("face_count", 0)) <= 0
            ):
                continue
            if ev.get("access_pin") and not admin:
                skipped_pin_events += 1
                continue
            searchable_events.append(ev)

        if not searchable_events:
            return jsonify({
                "success": False,
                "error": "No open indexed events are available to search.",
            }), 404
    else:
        try:
            event_id = validate_event_id(raw_event_id)
        except ValueError:
            return jsonify({
                "success": False,
                "error": "Invalid event ID.",
            }), 400

        event = get_event(event_id)
        if not event:
            return jsonify({
                "success": False,
                "error": "Event not found.",
            }), 404

        # Enforce Event PIN gate for non-admin guests when configured
        expected_pin = (event.get("access_pin") or "").strip()
        if expected_pin and not is_admin_authenticated():
            pin_ok = (
                (provided_pin and hmac.compare_digest(provided_pin, expected_pin))
                or verify_event_access_token(access_token, event_id, expected_pin)
            )
            if not pin_ok:
                return jsonify({
                    "success": False,
                    "pin_required": True,
                    "error": "This event is PIN-protected. Please enter the event PIN.",
                }), 403

    threshold = get_face_threshold()
    if raw_threshold is not None and raw_threshold != "":
        try:
            threshold = max(0.30, min(0.90, float(raw_threshold)))
        except ValueError:
            return jsonify({
                "success": False,
                "error": "Invalid threshold value",
            }), 400

    if not photo:
        return jsonify({
            "success": False,
            "error": "Photo is required",
        }), 400

    if not photo.filename:
        return jsonify({
            "success": False,
            "error": "Invalid filename",
        }), 400

    if not allowed_file(photo.filename):
        return jsonify({
            "success": False,
            "error": "Only JPG, JPEG, PNG and WEBP images are allowed",
        }), 400

    # Strict 5 MB selfie cap (even though app-level limit is higher for admin bulk uploads)
    photo.stream.seek(0, os.SEEK_END)
    file_size = photo.stream.tell()
    photo.stream.seek(0)
    if file_size > MAX_SELFIE_BYTES:
        return jsonify({
            "success": False,
            "error": "Selfie exceeds the 5 MB size limit.",
        }), 413

    os.makedirs(UPLOAD_FOLDER, exist_ok=True)
    extension = photo.filename.rsplit(".", 1)[1].lower()
    filename = f"{uuid.uuid4()}.{extension}"
    image_path = os.path.join(UPLOAD_FOLDER, filename)

    photo.save(image_path)

    try:
        if is_all_events:
            raw_results = search_events_batch(
                events=searchable_events,
                query_image=image_path,
                threshold=threshold,
            )

            signed_results = []
            for item in raw_results:
                ev_id = item["event_id"]
                fname = item["filename"]
                token = create_photo_token(ev_id, fname)
                quoted_name = quote(fname)
                quoted_token = quote(token)
                signed_results.append({
                    "event_id": ev_id,
                    "event_name": item.get("event_name", ""),
                    "event_date": item.get("event_date", ""),
                    "allow_download": bool(item.get("allow_download", True)),
                    "filename": fname,
                    "similarity": item["similarity"],
                    "token": token,
                    "url": f"/images/{ev_id}/{quoted_name}?token={quoted_token}",
                    "thumb_url": f"/images/{ev_id}/{quoted_name}?variant=thumb&token={quoted_token}",
                    "preview_url": f"/images/{ev_id}/{quoted_name}?variant=preview&token={quoted_token}",
                })

            search_id = save_search_session({
                "event_id": "all",
                "event_name": "All Campus Events",
                "allow_download": True,
                "watermark_enabled": False,
                "results": [
                    {
                        "event_id": r["event_id"],
                        "event_name": r["event_name"],
                        "event_date": r["event_date"],
                        "allow_download": r["allow_download"],
                        "filename": r["filename"],
                        "similarity": r["similarity"],
                    }
                    for r in signed_results
                ],
            })

            return jsonify({
                "success": True,
                "search_id": search_id,
                "event_id": "all",
                "event_name": "All Campus Events",
                "events_searched": len(searchable_events),
                "skipped_pin_events": skipped_pin_events,
                "allow_download": True,
                "watermark_enabled": False,
                "results": signed_results,
            })

        raw_results = search_event(
            event_id=event_id,
            query_image=image_path,
            threshold=threshold,
        )

        # Attach a signed, time-limited access token + fast WebP thumb/preview URLs
        signed_results = []
        for item in raw_results:
            fname = item["filename"]
            token = create_photo_token(event_id, fname)
            quoted_name = quote(fname)
            quoted_token = quote(token)
            signed_results.append({
                "event_id": event_id,
                "event_name": event.get("name", "") if event else "",
                "event_date": event.get("date", "") if event else "",
                "allow_download": bool(event.get("allow_download", True)) if event else True,
                "filename": fname,
                "similarity": item["similarity"],
                "token": token,
                "url": f"/images/{event_id}/{quoted_name}?token={quoted_token}",
                "thumb_url": f"/images/{event_id}/{quoted_name}?variant=thumb&token={quoted_token}",
                "preview_url": f"/images/{event_id}/{quoted_name}?variant=preview&token={quoted_token}",
            })

        search_id = save_search_session({
            "event_id": event_id,
            "event_name": event.get("name", "") if event else "",
            "allow_download": bool(event.get("allow_download", True)) if event else True,
            "watermark_enabled": bool(event.get("watermark_enabled", False)) if event else False,
            "results": [
                {
                    "event_id": r["event_id"],
                    "event_name": r["event_name"],
                    "event_date": r["event_date"],
                    "allow_download": r["allow_download"],
                    "filename": r["filename"],
                    "similarity": r["similarity"],
                }
                for r in signed_results
            ],
        })

        return jsonify({
            "success": True,
            "search_id": search_id,
            "event_id": event_id,
            "event_name": event.get("name", "") if event else "",
            "allow_download": bool(event.get("allow_download", True)) if event else True,
            "watermark_enabled": bool(event.get("watermark_enabled", False)) if event else False,
            "results": signed_results,
        })

    except Exception as exc:
        return jsonify({
            "success": False,
            "error": str(exc),
        }), 500

    finally:
        if os.path.exists(image_path):
            os.remove(image_path)


@search_bp.route("/api/search/session/<sid>", methods=["GET"])
def get_search_session(sid):
    session_data = load_search_session(str(sid or "").strip())
    if not session_data:
        return jsonify({
            "success": False,
            "error": "Search session expired or not found. Please run a new selfie search.",
        }), 404

    signed_results = []
    for item in session_data.get("results") or []:
        ev_id = item.get("event_id") or session_data.get("event_id")
        fname = item.get("filename")
        if not ev_id or not fname:
            continue
        token = create_photo_token(ev_id, fname)
        quoted_name = quote(fname)
        quoted_token = quote(token)
        signed_results.append({
            "event_id": ev_id,
            "event_name": item.get("event_name", ""),
            "event_date": item.get("event_date", ""),
            "allow_download": bool(item.get("allow_download", True)),
            "filename": fname,
            "similarity": float(item.get("similarity", 0)),
            "token": token,
            "url": f"/images/{ev_id}/{quoted_name}?token={quoted_token}",
            "thumb_url": f"/images/{ev_id}/{quoted_name}?variant=thumb&token={quoted_token}",
            "preview_url": f"/images/{ev_id}/{quoted_name}?variant=preview&token={quoted_token}",
        })

    return jsonify({
        "success": True,
        "search_id": sid,
        "event_id": session_data.get("event_id", ""),
        "event_name": session_data.get("event_name", ""),
        "allow_download": bool(session_data.get("allow_download", True)),
        "watermark_enabled": bool(session_data.get("watermark_enabled", False)),
        "results": signed_results,
    }), 200
