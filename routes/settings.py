from flask import Blueprint, jsonify, request

from services.settings_service import (
    get_settings,
    get_storage_backend,
    update_settings,
)
from utils.auth_utils import require_admin

settings_bp = Blueprint("settings", __name__)


@settings_bp.route("/api/settings", methods=["GET"])
@require_admin
def read_settings():
    return jsonify({
        "success": True,
        "storage": get_storage_backend(),
        "settings": get_settings(),
    })


@settings_bp.route("/api/settings", methods=["PUT"])
@require_admin
def save_settings():
    payload = request.get_json(silent=True)

    if not isinstance(payload, dict):
        return jsonify({
            "success": False,
            "error": "Invalid JSON payload.",
        }), 400

    updated = update_settings(payload)

    return jsonify({
        "success": True,
        "storage": get_storage_backend(),
        "settings": updated,
    })
