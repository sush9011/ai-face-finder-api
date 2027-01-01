from __future__ import annotations

import json
import os
import sqlite3
from datetime import datetime, timezone

from services.supabase_client import get_supabase

DATABASE_PATH = os.path.join("data", "ai_face_finder.db")

DEFAULT_FACE_THRESHOLD = 0.45

DEFAULT_SETTINGS = {
    "profile": {
        "name": "Sushant",
        "email": "admin@example.com",
    },
    "recognition": {
        "faceThreshold": DEFAULT_FACE_THRESHOLD,
        "autoIndex": True,
    },
    "events": {
        "autoSync": True,
        "indexAfterSync": True,
    },
    "updatedAt": None,
}


def _get_sqlite():
    os.makedirs("data", exist_ok=True)
    conn = sqlite3.connect(DATABASE_PATH)
    conn.row_factory = sqlite3.Row
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS admin_settings (
            id TEXT PRIMARY KEY,
            admin_name TEXT NOT NULL,
            admin_email TEXT NOT NULL,
            face_threshold REAL NOT NULL,
            auto_index INTEGER NOT NULL,
            auto_sync INTEGER NOT NULL,
            index_after_sync INTEGER NOT NULL,
            updated_at TEXT
        )
        """
    )
    return conn


def _clamp_threshold(value, fallback=DEFAULT_FACE_THRESHOLD):
    try:
        num = float(value)
    except (TypeError, ValueError):
        return fallback
    return round(max(0.30, min(0.90, num)), 2)


def _row_to_settings(row: dict) -> dict:
    return {
        "profile": {
            "name": str(row.get("admin_name") or DEFAULT_SETTINGS["profile"]["name"]).strip(),
            "email": str(row.get("admin_email") or DEFAULT_SETTINGS["profile"]["email"]).strip(),
        },
        "recognition": {
            "faceThreshold": _clamp_threshold(row.get("face_threshold"), DEFAULT_FACE_THRESHOLD),
            "autoIndex": bool(row.get("auto_index", True)),
        },
        "events": {
            "autoSync": bool(row.get("auto_sync", True)),
            "indexAfterSync": bool(row.get("index_after_sync", True)),
        },
        "updatedAt": row.get("updated_at"),
    }


def _normalize(raw: dict | None) -> dict:
    if not isinstance(raw, dict):
        return json.loads(json.dumps(DEFAULT_SETTINGS))

    profile_raw = raw.get("profile") if isinstance(raw.get("profile"), dict) else raw
    rec_raw = raw.get("recognition") if isinstance(raw.get("recognition"), dict) else raw
    events_raw = raw.get("events") if isinstance(raw.get("events"), dict) else raw

    name = profile_raw.get("name", DEFAULT_SETTINGS["profile"]["name"])
    email = profile_raw.get("email", DEFAULT_SETTINGS["profile"]["email"])

    threshold_val = (
        rec_raw.get("faceThreshold")
        if rec_raw.get("faceThreshold") is not None
        else rec_raw.get("face_threshold", raw.get("face_threshold", DEFAULT_FACE_THRESHOLD))
    )
    auto_index = rec_raw.get(
        "autoIndex",
        rec_raw.get("auto_index", raw.get("auto_index", True)),
    )
    auto_sync = events_raw.get(
        "autoSync",
        events_raw.get("auto_sync", raw.get("auto_sync", True)),
    )
    index_after_sync = events_raw.get(
        "indexAfterSync",
        events_raw.get("index_after_sync", raw.get("index_after_sync", True)),
    )
    updated_at = raw.get("updatedAt") or raw.get("updated_at")

    return {
        "profile": {
            "name": str(name).strip() or DEFAULT_SETTINGS["profile"]["name"],
            "email": str(email).strip() or DEFAULT_SETTINGS["profile"]["email"],
        },
        "recognition": {
            "faceThreshold": _clamp_threshold(threshold_val),
            "autoIndex": bool(auto_index),
        },
        "events": {
            "autoSync": bool(auto_sync),
            "indexAfterSync": bool(index_after_sync),
        },
        "updatedAt": str(updated_at) if updated_at else None,
    }


def get_storage_backend() -> str:
    return "supabase" if get_supabase() is not None else "sqlite"


def get_settings() -> dict:
    sb = get_supabase()
    if sb is not None:
        response = (
            sb.table("admin_settings")
            .select("*")
            .eq("id", "default")
            .limit(1)
            .execute()
        )
        rows = response.data or []
        if rows:
            return _row_to_settings(rows[0])
        return _normalize(None)

    conn = _get_sqlite()
    row = conn.execute(
        "SELECT * FROM admin_settings WHERE id = ?", ("default",)
    ).fetchone()
    conn.close()

    if not row:
        return _normalize(None)
    return _row_to_settings(dict(row))


def update_settings(payload: dict) -> dict:
    current = get_settings()
    merged = {
        "profile": {
            **current["profile"],
            **(payload.get("profile") if isinstance(payload.get("profile"), dict) else {}),
        },
        "recognition": {
            **current["recognition"],
            **(
                payload.get("recognition")
                if isinstance(payload.get("recognition"), dict)
                else {}
            ),
        },
        "events": {
            **current["events"],
            **(payload.get("events") if isinstance(payload.get("events"), dict) else {}),
        },
        "updatedAt": datetime.now(timezone.utc).isoformat(),
    }

    if "face_threshold" in payload and "recognition" not in payload:
        merged["recognition"]["faceThreshold"] = payload["face_threshold"]
    if "auto_index" in payload and "recognition" not in payload:
        merged["recognition"]["autoIndex"] = payload["auto_index"]
    if "auto_sync" in payload and "events" not in payload:
        merged["events"]["autoSync"] = payload["auto_sync"]
    if "index_after_sync" in payload and "events" not in payload:
        merged["events"]["indexAfterSync"] = payload["index_after_sync"]

    normalized = _normalize(merged)
    row_data = {
        "id": "default",
        "admin_name": normalized["profile"]["name"],
        "admin_email": normalized["profile"]["email"],
        "face_threshold": normalized["recognition"]["faceThreshold"],
        "auto_index": normalized["recognition"]["autoIndex"],
        "auto_sync": normalized["events"]["autoSync"],
        "index_after_sync": normalized["events"]["indexAfterSync"],
        "updated_at": normalized["updatedAt"],
    }

    sb = get_supabase()
    if sb is not None:
        sb.table("admin_settings").upsert(row_data, on_conflict="id").execute()
        return normalized

    conn = _get_sqlite()
    conn.execute(
        """
        INSERT INTO admin_settings (
            id, admin_name, admin_email, face_threshold,
            auto_index, auto_sync, index_after_sync, updated_at
        )
        VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(id) DO UPDATE SET
            admin_name = excluded.admin_name,
            admin_email = excluded.admin_email,
            face_threshold = excluded.face_threshold,
            auto_index = excluded.auto_index,
            auto_sync = excluded.auto_sync,
            index_after_sync = excluded.index_after_sync,
            updated_at = excluded.updated_at
        """,
        (
            "default",
            row_data["admin_name"],
            row_data["admin_email"],
            row_data["face_threshold"],
            int(row_data["auto_index"]),
            int(row_data["auto_sync"]),
            int(row_data["index_after_sync"]),
            row_data["updated_at"],
        ),
    )
    conn.commit()
    conn.close()
    return normalized


def get_face_threshold() -> float:
    return get_settings()["recognition"]["faceThreshold"]
