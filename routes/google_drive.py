import os
import time

from flask import Blueprint, jsonify, redirect, request, session
from google_auth_oauthlib.flow import Flow
from googleapiclient.discovery import build

from services.google_drive_service import SCOPES, get_event_folders
from services.oauth_token_service import (
    delete_google_credentials,
    load_google_credentials,
    save_google_credentials,
)
from services.runtime_state_service import (
    delete_job_progress,
    get_job_progress,
    set_job_progress,
)
from utils.auth_utils import require_admin

google_drive_bp = Blueprint("google_drive", __name__)

CLIENT_SECRET_FILE = "client_secret.json"
OAUTH_STATE_TTL_SECONDS = 600  # 10 minutes


def _frontend_url() -> str:
    return (os.environ.get("FRONTEND_URL") or "http://localhost:3000").rstrip("/")


def _oauth_redirect_uri() -> str:
    explicit = (os.environ.get("GOOGLE_REDIRECT_URI") or "").strip()
    if explicit:
        return explicit
    # Use the public backend host (default http://localhost:8000) rather than
    # the internal proxy address (127.0.0.1:8000) so it matches Google Console config.
    host = os.environ.get("FLASK_HOST", "localhost")
    port = os.environ.get("FLASK_PORT", "8000")
    scheme = "https" if os.environ.get("FLASK_ENV") == "production" else "http"
    return f"{scheme}://{host}:{port}/api/google/callback"


@google_drive_bp.route("/api/google/disconnect", methods=["POST"])
@require_admin
def disconnect_google():
    delete_google_credentials()
    session.pop("google_credentials", None)
    session.modified = True

    return jsonify({
        "success": True,
        "message": "Google Drive disconnected successfully.",
    }), 200


@google_drive_bp.route("/api/google/connect")
@require_admin
def connect_google():
    flow = Flow.from_client_secrets_file(
        CLIENT_SECRET_FILE,
        scopes=SCOPES,
    )
    flow.redirect_uri = _oauth_redirect_uri()

    authorization_url, state = flow.authorization_url(
        access_type="offline",
        include_granted_scopes="true",
        prompt="consent",
    )

    # Persist one-time OAuth state + PKCE verifier server-side so Google's
    # cross-origin redirect callback works without relying on browser cookies.
    set_job_progress(
        "oauth_state",
        state,
        {
            "code_verifier": flow.code_verifier or "",
            "redirect_uri": flow.redirect_uri,
            "expires_at": time.time() + OAUTH_STATE_TTL_SECONDS,
        },
    )

    return redirect(authorization_url)


@google_drive_bp.route("/api/google/callback")
def google_callback():
    state = (request.args.get("state") or "").strip()
    code = (request.args.get("code") or "").strip()
    oauth_error = (request.args.get("error") or "").strip()

    if oauth_error:
        if state:
            delete_job_progress("oauth_state", state)
        return redirect(f"{_frontend_url()}/admin/drive?error={oauth_error}")

    if not state or not code:
        return jsonify({
            "success": False,
            "error": "Missing OAuth state or authorization code.",
        }), 400

    stored = get_job_progress("oauth_state", state)
    # Consume one-time state immediately to prevent replay attacks
    delete_job_progress("oauth_state", state)

    if not stored or float(stored.get("expires_at", 0)) < time.time():
        return jsonify({
            "success": False,
            "error": "OAuth session expired. Please reconnect Google Drive.",
        }), 400

    code_verifier = stored.get("code_verifier") or ""
    redirect_uri = stored.get("redirect_uri") or _oauth_redirect_uri()

    if not code_verifier:
        return jsonify({
            "success": False,
            "error": "OAuth code verifier missing. Please reconnect Google Drive.",
        }), 400

    flow = Flow.from_client_secrets_file(
        CLIENT_SECRET_FILE,
        scopes=SCOPES,
        state=state,
    )
    flow.redirect_uri = redirect_uri
    flow.code_verifier = code_verifier

    flow.fetch_token(code=code)
    credentials = flow.credentials

    if not credentials.token:
        return jsonify({
            "success": False,
            "error": "Google access token was not received.",
        }), 500

    userinfo_service = build("oauth2", "v2", credentials=credentials)
    userinfo = userinfo_service.userinfo().get().execute()
    google_email = userinfo.get("email")

    # Store OAuth tokens encrypted server-side in DB (never in client cookie)
    save_google_credentials({
        "token": credentials.token,
        "refresh_token": credentials.refresh_token,
        "token_uri": credentials.token_uri,
        "client_id": credentials.client_id,
        "client_secret": credentials.client_secret,
        "scopes": list(credentials.scopes) if credentials.scopes else SCOPES,
        "email": google_email,
    })

    session.pop("google_credentials", None)
    session.modified = True

    return redirect(f"{_frontend_url()}/admin/drive")


@google_drive_bp.route("/api/google/status")
@require_admin
def google_status():
    credentials = load_google_credentials()

    return jsonify({
        "connected": bool(credentials and credentials.get("token")),
        "has_token": bool(credentials and credentials.get("token")),
        "has_refresh_token": bool(credentials and credentials.get("refresh_token")),
        "email": credentials.get("email") if credentials else None,
    })


@google_drive_bp.route("/api/google/events")
@require_admin
def google_events():
    credentials = load_google_credentials()

    if not credentials:
        return jsonify({
            "success": False,
            "connected": False,
            "error": "Google Drive is not connected.",
        }), 401

    try:
        folders = get_event_folders(credentials)
        return jsonify({
            "success": True,
            "connected": True,
            "events": folders,
        }), 200
    except Exception as exc:
        return jsonify({
            "success": False,
            "error": str(exc),
        }), 500
