from __future__ import annotations

import os
import tempfile
import zipfile

from dotenv import load_dotenv

load_dotenv()

is_production = os.environ.get("FLASK_ENV", "development").lower() == "production"

# Allow HTTP OAuth callback only in local development, never in production
if not is_production and os.environ.get("OAUTHLIB_INSECURE_TRANSPORT") is None:
    os.environ["OAUTHLIB_INSECURE_TRANSPORT"] = "1"

from flask import (
    Flask,
    Response,
    jsonify,
    request,
    send_file,
    send_from_directory,
)
from flask_cors import CORS

from models.event import get_event, init_db, recover_stale_event_statuses
from routes.admin_ops import admin_ops_bp
from routes.auth import auth_bp
from routes.events import events_bp
from routes.google_drive import google_drive_bp
from routes.search import search_bp
from routes.settings import settings_bp
from services.image_pipeline import ensure_preview, ensure_thumbnail
from services.runtime_state_service import clear_all_event_locks
from utils.auth_utils import is_admin_authenticated, verify_photo_token
from utils.path_utils import get_safe_event_dir, get_safe_event_file, validate_event_id
from utils.rate_limit import rate_limit

# =====================================================
# Flask App
# =====================================================

app = Flask(__name__)

secret_key = os.environ.get("FLASK_SECRET_KEY", "").strip()
if not secret_key:
    if is_production:
        raise RuntimeError("FLASK_SECRET_KEY must be set in production.")
    secret_key = "dev-only-insecure-secret-key"

app.secret_key = secret_key

# Server-side 50 MB request cap (supports batched admin uploads; selfie search enforces 5 MB)
MAX_UPLOAD_MB = int(os.environ.get("MAX_UPLOAD_MB", "50"))
app.config.update(
    MAX_CONTENT_LENGTH=MAX_UPLOAD_MB * 1024 * 1024,
    SESSION_COOKIE_NAME="ai_face_session",
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SAMESITE="Lax",
    SESSION_COOKIE_SECURE=is_production,
)


@app.errorhandler(413)
def file_too_large(_err):
    return jsonify({
        "success": False,
        "error": f"Uploaded file exceeds the {MAX_UPLOAD_MB} MB limit.",
    }), 413


# =====================================================
# CORS
# =====================================================

raw_origins = os.environ.get("CORS_ORIGINS", "http://localhost:3000")
allowed_origins = [o.strip() for o in raw_origins.split(",") if o.strip()]

CORS(
    app,
    origins=allowed_origins,
    supports_credentials=True,
)


# =====================================================
# Database & Blueprints
# =====================================================

init_db()
clear_all_event_locks()
recover_stale_event_statuses()

app.register_blueprint(search_bp)
app.register_blueprint(google_drive_bp)
app.register_blueprint(auth_bp)
app.register_blueprint(events_bp)
app.register_blueprint(settings_bp)
app.register_blueprint(admin_ops_bp)


@app.route("/")
def home():
    from services.face_service import get_active_face_engine

    return {
        "success": True,
        "message": "AI Face Finder API is running",
        "face_engine": get_active_face_engine(),
    }


# =====================================================
# Serve Event Images (Admin Session OR Signed Photo Token)
# =====================================================

@app.route("/images/<event_id>/<filename>")
def serve_image(event_id, filename):
    try:
        images_dir, safe_filename = get_safe_event_file(event_id, filename)
    except ValueError:
        return jsonify({"success": False, "error": "Invalid image path."}), 400

    admin = is_admin_authenticated()
    token = request.args.get("token")
    if not admin and not verify_photo_token(token, event_id, safe_filename):
        return jsonify({
            "success": False,
            "error": "Access denied. Valid match token or admin session required.",
        }), 403

    variant = (request.args.get("variant") or "original").strip().lower()
    event = get_event(event_id) or {}
    watermark_enabled = bool(event.get("watermark_enabled", False))
    watermark_text = str(event.get("watermark_text") or event.get("name") or "")
    allow_download = bool(event.get("allow_download", True))

    try:
        if variant == "thumb":
            thumb_path = ensure_thumbnail(event_id, safe_filename)
            resp = send_file(thumb_path, mimetype="image/webp")
            resp.headers["Cache-Control"] = "private, max-age=3600"
            return resp

        if variant == "preview" or (not admin and not allow_download):
            preview_path = ensure_preview(
                event_id,
                safe_filename,
                watermark_enabled=watermark_enabled and not admin,
                watermark_text=watermark_text,
            )
            resp = send_file(preview_path, mimetype="image/webp")
            resp.headers["Cache-Control"] = "private, max-age=3600"
            return resp
    except FileNotFoundError:
        return jsonify({"success": False, "error": "Image not found."}), 404
    except Exception:
        # Fall back to original if Pillow cannot decode an exotic format
        pass

    return send_from_directory(images_dir, safe_filename)


# =====================================================
# Serve Cropped Face Cluster Avatars (Admin Only)
# =====================================================

@app.route("/avatars/<event_id>/<filename>")
def serve_avatar(event_id, filename):
    if not is_admin_authenticated():
        return jsonify({"success": False, "error": "Admin authentication required."}), 403
    try:
        avatars_dir = get_safe_event_dir(event_id, "avatars")
        safe_name = os.path.basename(str(filename or ""))
        if not safe_name or not safe_name.endswith(".webp"):
            raise ValueError("Invalid avatar filename.")
    except ValueError:
        return jsonify({"success": False, "error": "Invalid avatar path."}), 400

    avatar_path = os.path.join(avatars_dir, safe_name)
    if not os.path.isfile(avatar_path):
        return jsonify({"success": False, "error": "Avatar not found."}), 404

    resp = send_file(avatar_path, mimetype="image/webp")
    resp.headers["Cache-Control"] = "private, max-age=3600"
    return resp


# =====================================================
# Streaming ZIP Download (Admin Session OR Signed Tokens)
# =====================================================

@app.route("/api/download-zip", methods=["POST"])
@app.route("/download-zip", methods=["POST"])
@rate_limit(limit=10, window_seconds=60, scope="zip_download", skip_if_admin=True)
def download_zip():
    data = request.get_json(silent=True) or {}
    items = data.get("items")
    admin = is_admin_authenticated()
    verified_files: list[tuple[str, str]] = []
    download_name = "campus_matched_photos.zip"

    if isinstance(items, list) and items:
        # Multi-event ZIP download: items = [{ event_id, filename, token }]
        event_cache: dict[str, dict] = {}
        used_arcnames: set[str] = set()

        for entry in items:
            if not isinstance(entry, dict):
                continue
            raw_ev = entry.get("event_id")
            raw_fname = entry.get("filename")
            token = entry.get("token")
            if not raw_ev or not raw_fname:
                continue

            try:
                ev_id = validate_event_id(str(raw_ev))
                images_dir, safe_name = get_safe_event_file(ev_id, str(raw_fname))
            except ValueError:
                continue

            ev = event_cache.get(ev_id)
            if ev is None:
                ev = get_event(ev_id) or {}
                event_cache[ev_id] = ev

            if not admin:
                if not bool(ev.get("allow_download", True)):
                    continue
                if not verify_photo_token(token, ev_id, safe_name):
                    continue

            file_path = os.path.join(images_dir, safe_name)
            if not os.path.isfile(file_path):
                continue

            folder_label = "".join(
                c if c.isalnum() or c in (" ", "-", "_") else "_"
                for c in str(ev.get("name") or ev_id)
            ).strip() or ev_id
            arcname = f"{folder_label}/{safe_name}"
            if arcname in used_arcnames:
                arcname = f"{folder_label}/{ev_id[:6]}_{safe_name}"
            used_arcnames.add(arcname)
            verified_files.append((file_path, arcname))
    else:
        raw_event_id = data.get("event_id")
        filenames = data.get("filenames", [])
        tokens_map = data.get("tokens") if isinstance(data.get("tokens"), dict) else {}

        if not raw_event_id:
            return jsonify({
                "success": False,
                "error": "Event ID is required.",
                "message": "Event ID is required.",
            }), 400

        try:
            event_id = validate_event_id(raw_event_id)
        except ValueError:
            return jsonify({
                "success": False,
                "error": "Invalid event ID.",
                "message": "Invalid event ID.",
            }), 400

        if not filenames or not isinstance(filenames, list):
            return jsonify({
                "success": False,
                "error": "Filenames are required.",
                "message": "Filenames are required.",
            }), 400

        event = get_event(event_id) or {}
        if not admin and not bool(event.get("allow_download", True)):
            return jsonify({
                "success": False,
                "error": "Original downloads are disabled for this event.",
                "message": "Original downloads are disabled for this event.",
            }), 403

        download_name = f"event_{event_id}_photos.zip"

        for raw_name in filenames:
            try:
                images_dir, safe_name = get_safe_event_file(event_id, str(raw_name))
            except ValueError:
                continue

            if not admin:
                token = tokens_map.get(safe_name) or tokens_map.get(str(raw_name))
                if not verify_photo_token(token, event_id, safe_name):
                    continue

            file_path = os.path.join(images_dir, safe_name)
            if os.path.isfile(file_path):
                verified_files.append((file_path, safe_name))

    if not verified_files:
        return jsonify({
            "success": False,
            "error": "No authorized matching photo files found on server.",
            "message": "No authorized matching photo files found on server.",
        }), 403 if not admin else 404

    # Prefer true streaming ZIP via zipstream-ng to avoid RAM spikes
    try:
        from zipstream import ZipStream

        zs = ZipStream(compress_type=zipfile.ZIP_STORED)
        for file_path, safe_name in verified_files:
            zs.add_path(file_path, arcname=safe_name)

        return Response(
            zs,
            mimetype="application/zip",
            headers={
                "Content-Disposition": f'attachment; filename="{download_name}"',
            },
        )
    except ImportError:
        # Disk-backed spooled fallback (spills to disk past 8 MB instead of OOMing RAM)
        spooled = tempfile.SpooledTemporaryFile(max_size=8 * 1024 * 1024)
        with zipfile.ZipFile(spooled, "w", zipfile.ZIP_STORED) as zf:
            for file_path, safe_name in verified_files:
                zf.write(file_path, arcname=safe_name)
        spooled.seek(0)
        return send_file(
            spooled,
            mimetype="application/zip",
            as_attachment=True,
            download_name=download_name,
        )


if __name__ == "__main__":
    host = os.environ.get("FLASK_HOST", "localhost")
    port = int(os.environ.get("FLASK_PORT", "8000"))
    debug = (
        os.environ.get("FLASK_DEBUG", "false" if is_production else "true").lower()
        == "true"
    )
    app.run(host=host, port=port, debug=debug)
