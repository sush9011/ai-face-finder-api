from __future__ import annotations

import hashlib
import hmac
import os
import secrets
import time
from functools import wraps

from flask import current_app, jsonify, request, session
from itsdangerous import BadSignature, SignatureExpired, URLSafeTimedSerializer

from services.runtime_state_service import is_token_revoked, revoke_token_jti

ADMIN_COOKIE_NAME = "admin_session"
ADMIN_TOKEN_SALT = "ai-face-finder-admin-auth-v1"
PHOTO_TOKEN_SALT = "ai-face-finder-photo-access-v1"
EVENT_PIN_SALT = "ai-face-finder-event-pin-v1"

DEFAULT_SESSION_AGE = 60 * 60 * 12          # 12 hours
REMEMBER_ME_SESSION_AGE = 60 * 60 * 24 * 7  # 7 days
PHOTO_TOKEN_AGE = 60 * 60 * 6               # 6 hours
EVENT_PIN_TOKEN_AGE = 60 * 60 * 12          # 12 hours


def _get_serializer(salt: str) -> URLSafeTimedSerializer:
    secret = current_app.secret_key or os.environ.get("FLASK_SECRET_KEY")
    if not secret:
        raise RuntimeError("FLASK_SECRET_KEY is not configured.")
    return URLSafeTimedSerializer(secret_key=secret, salt=salt)


def create_admin_token(email: str, remember_me: bool = False) -> tuple[str, int]:
    max_age = REMEMBER_ME_SESSION_AGE if remember_me else DEFAULT_SESSION_AGE
    serializer = _get_serializer(ADMIN_TOKEN_SALT)
    payload = {
        "email": email,
        "role": "admin",
        "jti": secrets.token_hex(16),
        "max_age": max_age,
    }
    return serializer.dumps(payload), max_age


def extract_admin_token() -> str | None:
    auth_header = request.headers.get("Authorization", "")
    if auth_header.startswith("Bearer "):
        token = auth_header[7:].strip()
        if token:
            return token

    cookie_token = request.cookies.get(ADMIN_COOKIE_NAME)
    if cookie_token:
        return cookie_token

    return None


def verify_admin_token(token: str | None) -> dict | None:
    if not token:
        return None
    try:
        serializer = _get_serializer(ADMIN_TOKEN_SALT)
        # First verify signature with the maximum possible age
        data = serializer.loads(token, max_age=REMEMBER_ME_SESSION_AGE)
        if not isinstance(data, dict) or data.get("role") != "admin":
            return None
        jti = data.get("jti")
        if jti and is_token_revoked(jti):
            return None
        # Also honor per-token max_age (e.g. 12h when remember_me=False)
        token_max_age = int(data.get("max_age") or DEFAULT_SESSION_AGE)
        serializer.loads(token, max_age=token_max_age)
        return data
    except (BadSignature, SignatureExpired, ValueError, TypeError):
        return None


def revoke_admin_token(token: str | None):
    if not token:
        return
    try:
        serializer = _get_serializer(ADMIN_TOKEN_SALT)
        data = serializer.loads(token, max_age=REMEMBER_ME_SESSION_AGE)
        jti = data.get("jti")
        if jti:
            revoke_token_jti(jti, time.time() + REMEMBER_ME_SESSION_AGE)
    except Exception:
        pass


def is_admin_authenticated() -> bool:
    token = extract_admin_token()
    if token:
        # When an explicit token is presented, ALWAYS verify signature, expiry & revocation.
        return verify_admin_token(token) is not None
    return session.get("admin_authenticated") is True


def get_current_admin() -> dict | None:
    token = extract_admin_token()
    if token:
        return verify_admin_token(token)
    if session.get("admin_authenticated") is True:
        return {
            "email": session.get("admin_email", ""),
            "role": "admin",
        }
    return None


def require_admin(fn):
    @wraps(fn)
    def wrapper(*args, **kwargs):
        if not is_admin_authenticated():
            return jsonify({
                "success": False,
                "message": "Admin authentication required.",
                "error": "Admin authentication required.",
            }), 401
        return fn(*args, **kwargs)

    return wrapper


# =====================================================
# Signed Photo Access Tokens (for matched guest photos)
# =====================================================

def create_photo_token(event_id: str, filename: str) -> str:
    serializer = _get_serializer(PHOTO_TOKEN_SALT)
    return serializer.dumps({
        "e": event_id,
        "f": os.path.basename(filename),
    })


def verify_photo_token(token: str | None, event_id: str, filename: str) -> bool:
    if not token:
        return False
    try:
        serializer = _get_serializer(PHOTO_TOKEN_SALT)
        data = serializer.loads(token, max_age=PHOTO_TOKEN_AGE)
        if not isinstance(data, dict):
            return False
        return (
            hmac.compare_digest(str(data.get("e", "")), str(event_id))
            and hmac.compare_digest(str(data.get("f", "")), os.path.basename(filename))
        )
    except (BadSignature, SignatureExpired, ValueError, TypeError):
        return False


# =====================================================
# Event PIN Access Tokens (for PIN-protected events)
# =====================================================

def _pin_digest(pin: str) -> str:
    secret = (current_app.secret_key or os.environ.get("FLASK_SECRET_KEY") or "").encode(
        "utf-8"
    )
    return hmac.new(secret, str(pin).strip().encode("utf-8"), hashlib.sha256).hexdigest()


def create_event_access_token(event_id: str, pin: str) -> str:
    serializer = _get_serializer(EVENT_PIN_SALT)
    return serializer.dumps({
        "e": str(event_id),
        "ph": _pin_digest(pin),
    })


def verify_event_access_token(
    token: str | None, event_id: str, expected_pin: str
) -> bool:
    if not token or not expected_pin:
        return False
    try:
        serializer = _get_serializer(EVENT_PIN_SALT)
        data = serializer.loads(token, max_age=EVENT_PIN_TOKEN_AGE)
        if not isinstance(data, dict):
            return False
        token_hash = str(data.get("ph", ""))
        expected_hash = _pin_digest(expected_pin)
        return (
            hmac.compare_digest(str(data.get("e", "")), str(event_id))
            and bool(token_hash)
            and hmac.compare_digest(token_hash, expected_hash)
        )
    except (BadSignature, SignatureExpired, ValueError, TypeError):
        return False
