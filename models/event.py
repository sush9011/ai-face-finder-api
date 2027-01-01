import sqlite3
import os
from datetime import datetime, timezone

from services.supabase_client import get_supabase

DATABASE_PATH = os.path.join("data", "ai_face_finder.db")


def _now_iso():
    return datetime.now(timezone.utc).isoformat()


def get_db():
    os.makedirs("data", exist_ok=True)
    connection = sqlite3.connect(DATABASE_PATH)
    connection.row_factory = sqlite3.Row
    return connection


def _normalize_event_row(row: dict | None) -> dict | None:
    if not row:
        return None
    data = dict(row)
    pin = data.get("access_pin")
    data["access_pin"] = str(pin).strip() if pin else None
    data["pin_required"] = bool(data["access_pin"])
    data["watermark_enabled"] = bool(data.get("watermark_enabled", False))
    data["watermark_text"] = str(data.get("watermark_text") or "").strip()
    allow_dl = data.get("allow_download")
    data["allow_download"] = True if allow_dl is None else bool(allow_dl)
    return data


def init_db():
    if get_supabase() is not None:
        return

    connection = get_db()
    connection.execute(
        """
        CREATE TABLE IF NOT EXISTS events (
            id TEXT PRIMARY KEY,
            name TEXT NOT NULL,
            date TEXT NOT NULL,
            drive_folder_id TEXT,
            drive_folder_name TEXT,
            status TEXT NOT NULL DEFAULT 'Ready',
            photo_count INTEGER NOT NULL DEFAULT 0,
            face_count INTEGER NOT NULL DEFAULT 0,
            access_pin TEXT,
            watermark_enabled INTEGER NOT NULL DEFAULT 0,
            watermark_text TEXT NOT NULL DEFAULT '',
            allow_download INTEGER NOT NULL DEFAULT 1,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        )
        """
    )
    # Safe idempotent migration for existing SQLite databases
    existing_cols = {
        row["name"]
        for row in connection.execute("PRAGMA table_info(events)").fetchall()
    }
    migrations = [
        ("access_pin", "ALTER TABLE events ADD COLUMN access_pin TEXT"),
        (
            "watermark_enabled",
            "ALTER TABLE events ADD COLUMN watermark_enabled INTEGER NOT NULL DEFAULT 0",
        ),
        (
            "watermark_text",
            "ALTER TABLE events ADD COLUMN watermark_text TEXT NOT NULL DEFAULT ''",
        ),
        (
            "allow_download",
            "ALTER TABLE events ADD COLUMN allow_download INTEGER NOT NULL DEFAULT 1",
        ),
    ]
    for col, sql in migrations:
        if col not in existing_cols:
            connection.execute(sql)

    connection.commit()
    connection.close()


def create_event(
    event_id,
    name,
    date,
    drive_folder_id=None,
    drive_folder_name=None,
    access_pin=None,
    watermark_enabled=False,
    watermark_text="",
    allow_download=True,
):
    now = _now_iso()
    clean_pin = str(access_pin).strip() if access_pin else None
    clean_wm_text = str(watermark_text or "").strip()
    sb = get_supabase()

    if sb is not None:
        payload = {
            "id": event_id,
            "name": name,
            "date": date,
            "drive_folder_id": drive_folder_id,
            "drive_folder_name": drive_folder_name,
            "status": "Ready",
            "photo_count": 0,
            "face_count": 0,
            "access_pin": clean_pin,
            "watermark_enabled": bool(watermark_enabled),
            "watermark_text": clean_wm_text,
            "allow_download": bool(allow_download),
            "created_at": now,
            "updated_at": now,
        }
        try:
            sb.table("events").insert(payload).execute()
        except Exception as exc:
            print(f"[events] Supabase create_event extended columns failed, retrying minimal insert: {exc}")
            # Fallback if Supabase table hasn't run the new migration columns yet
            for key in ("access_pin", "watermark_enabled", "watermark_text", "allow_download"):
                payload.pop(key, None)
            sb.table("events").insert(payload).execute()
        return

    connection = get_db()
    connection.execute(
        """
        INSERT INTO events (
            id, name, date, drive_folder_id, drive_folder_name,
            status, photo_count, face_count,
            access_pin, watermark_enabled, watermark_text, allow_download,
            created_at, updated_at
        )
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            event_id,
            name,
            date,
            drive_folder_id,
            drive_folder_name,
            "Ready",
            0,
            0,
            clean_pin,
            int(bool(watermark_enabled)),
            clean_wm_text,
            int(bool(allow_download)),
            now,
            now,
        ),
    )
    connection.commit()
    connection.close()


def get_events():
    sb = get_supabase()
    if sb is not None:
        response = (
            sb.table("events")
            .select("*")
            .order("created_at", desc=True)
            .execute()
        )
        return [_normalize_event_row(ev) for ev in (response.data or [])]

    connection = get_db()
    events = connection.execute(
        """
        SELECT *
        FROM events
        ORDER BY created_at DESC
        """
    ).fetchall()
    connection.close()
    return [_normalize_event_row(dict(event)) for event in events]


def get_event(event_id):
    sb = get_supabase()
    if sb is not None:
        response = (
            sb.table("events")
            .select("*")
            .eq("id", event_id)
            .limit(1)
            .execute()
        )
        rows = response.data or []
        return _normalize_event_row(rows[0]) if rows else None

    connection = get_db()
    event = connection.execute(
        """
        SELECT *
        FROM events
        WHERE id = ?
        """,
        (event_id,),
    ).fetchone()
    connection.close()
    return _normalize_event_row(dict(event)) if event else None


def update_event_sync(event_id, photo_count, status="Ready"):
    now = _now_iso()
    sb = get_supabase()
    if sb is not None:
        sb.table("events").update(
            {
                "photo_count": photo_count,
                "status": status,
                "updated_at": now,
            }
        ).eq("id", event_id).execute()
        return

    connection = get_db()
    connection.execute(
        """
        UPDATE events
        SET photo_count = ?, status = ?, updated_at = ?
        WHERE id = ?
        """,
        (photo_count, status, now, event_id),
    )
    connection.commit()
    connection.close()


def update_event_drive_folder(event_id, drive_folder_id, drive_folder_name):
    now = _now_iso()
    sb = get_supabase()
    if sb is not None:
        sb.table("events").update(
            {
                "drive_folder_id": drive_folder_id,
                "drive_folder_name": drive_folder_name,
                "updated_at": now,
            }
        ).eq("id", event_id).execute()
        return

    connection = get_db()
    connection.execute(
        """
        UPDATE events
        SET drive_folder_id = ?, drive_folder_name = ?, updated_at = ?
        WHERE id = ?
        """,
        (drive_folder_id, drive_folder_name, now, event_id),
    )
    connection.commit()
    connection.close()


def update_event_face_count(event_id, face_count, status="Ready"):
    now = _now_iso()
    sb = get_supabase()
    if sb is not None:
        sb.table("events").update(
            {
                "face_count": face_count,
                "status": status,
                "updated_at": now,
            }
        ).eq("id", event_id).execute()
        return

    connection = get_db()
    connection.execute(
        """
        UPDATE events
        SET face_count = ?, status = ?, updated_at = ?
        WHERE id = ?
        """,
        (face_count, status, now, event_id),
    )
    connection.commit()
    connection.close()


def update_event(
    event_id,
    name,
    date,
    access_pin=...,
    watermark_enabled=...,
    watermark_text=...,
    allow_download=...,
):
    now = _now_iso()
    updates = {
        "name": name,
        "date": date,
        "updated_at": now,
    }
    if access_pin is not ...:
        updates["access_pin"] = str(access_pin).strip() if access_pin else None
    if watermark_enabled is not ...:
        updates["watermark_enabled"] = bool(watermark_enabled)
    if watermark_text is not ...:
        updates["watermark_text"] = str(watermark_text or "").strip()
    if allow_download is not ...:
        updates["allow_download"] = bool(allow_download)

    sb = get_supabase()
    if sb is not None:
        try:
            sb.table("events").update(updates).eq("id", event_id).execute()
        except Exception as exc:
            print(f"[events] Supabase update_event extended columns failed, retrying minimal update: {exc}")
            sb.table("events").update(
                {"name": name, "date": date, "updated_at": now}
            ).eq("id", event_id).execute()
        return

    set_clauses = []
    values = []
    for col, val in updates.items():
        set_clauses.append(f"{col} = ?")
        if col in ("watermark_enabled", "allow_download"):
            values.append(int(bool(val)))
        else:
            values.append(val)
    values.append(event_id)

    connection = get_db()
    connection.execute(
        f"UPDATE events SET {', '.join(set_clauses)} WHERE id = ?",
        tuple(values),
    )
    connection.commit()
    connection.close()


def recover_stale_event_statuses():
    """
    On server startup, recover any events left stuck in 'Indexing' or 'Syncing'
    after an unexpected restart/crash back to 'Ready'.
    """
    now = _now_iso()
    sb = get_supabase()
    if sb is not None:
        try:
            sb.table("events").update(
                {"status": "Ready", "updated_at": now}
            ).in_("status", ["Indexing", "Syncing"]).execute()
            return
        except Exception:
            pass

    connection = get_db()
    connection.execute(
        """
        UPDATE events
        SET status = 'Ready', updated_at = ?
        WHERE status IN ('Indexing', 'Syncing')
        """,
        (now,),
    )
    connection.commit()
    connection.close()


def delete_event(event_id):
    sb = get_supabase()
    if sb is not None:
        sb.table("events").delete().eq("id", event_id).execute()
        return

    connection = get_db()
    connection.execute(
        """
        DELETE FROM events
        WHERE id = ?
        """,
        (event_id,),
    )
    connection.commit()
    connection.close()
