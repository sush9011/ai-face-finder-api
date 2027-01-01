import hmac
import os

from flask import Blueprint, jsonify, request, session
from werkzeug.security import check_password_hash

from utils.auth_utils import (
    ADMIN_COOKIE_NAME,
    create_admin_token,
    extract_admin_token,
    get_current_admin,
    revoke_admin_token,
)
from utils.rate_limit import rate_limit

auth_bp = Blueprint(
    "auth",
    __name__,
    url_prefix="/api/auth",
)


@auth_bp.route("/login", methods=["POST"])
@rate_limit(limit=10, window_seconds=300, scope="auth_login")
def login():
    data = request.get_json(silent=True) or {}

    email = str(data.get("email", "")).strip()
    password = str(data.get("password", ""))
    remember_me = bool(data.get("rememberMe", False))

    admin_email = os.environ.get("ADMIN_EMAIL", "").strip()
    admin_password_hash = os.environ.get("ADMIN_PASSWORD_HASH", "")

    if not email or not password:
        return jsonify({
            "message": "Email and password are required."
        }), 400

    if not admin_email or not admin_password_hash:
        return jsonify({
            "message": "Admin credentials are not configured on the server."
        }), 500

    if not hmac.compare_digest(email, admin_email) or not check_password_hash(
        admin_password_hash, password
    ):
        return jsonify({
            "message": "Invalid email or password."
        }), 401

    token, max_age = create_admin_token(email=email, remember_me=remember_me)

    session["admin_authenticated"] = True
    session["admin_email"] = email
    session.permanent = remember_me

    response = jsonify({
        "success": True,
        "message": "Login successful.",
        "token": token,
        "max_age": max_age,
        "user": {
            "email": email,
            "role": "admin",
        },
    })

    is_prod = os.environ.get("FLASK_ENV") == "production"
    response.set_cookie(
        ADMIN_COOKIE_NAME,
        token,
        max_age=max_age,
        httponly=True,
        secure=is_prod,
        samesite="Lax",
        path="/",
    )

    return response, 200


@auth_bp.route("/logout", methods=["POST"])
def logout():
    token = extract_admin_token()
    revoke_admin_token(token)
    session.clear()

    is_prod = os.environ.get("FLASK_ENV") == "production"
    response = jsonify({
        "success": True,
        "message": "Signed out successfully.",
    })
    response.set_cookie(
        ADMIN_COOKIE_NAME,
        "",
        max_age=0,
        httponly=True,
        secure=is_prod,
        samesite="Lax",
        path="/",
    )
    return response, 200


@auth_bp.route("/me", methods=["GET"])
def me():
    admin = get_current_admin()
    if not admin:
        return jsonify({
            "authenticated": False,
            "message": "Not authenticated.",
        }), 401

    return jsonify({
        "authenticated": True,
        "user": {
            "email": admin.get("email", ""),
            "role": "admin",
        },
    }), 200
