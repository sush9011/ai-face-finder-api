import os
import sqlite3
import uuid
from datetime import datetime, timezone

from services.supabase_client import get_supabase

DATABASE_PATH = os.path.join("data", "ai_face_finder.db")


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _get_sqlite():
    os.makedirs("data", exist_ok=True)
    conn = sqlite3.connect(DATABASE_PATH)
    conn.row_factory = sqlite3.Row
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS takedown_requests (
            id TEXT PRIMARY KEY,
            event_id TEXT NOT NULL,
            event_name TEXT NOT NULL DEFAULT '',
            filename TEXT NOT NULL,
            requester_name TEXT NOT NULL DEFAULT '',
            requester_email TEXT NOT NULL DEFAULT '',
            reason TEXT NOT NULL DEFAULT '',
            status TEXT NOT NULL DEFAULT 'pending',
            created_at TEXT NOT NULL,
            resolved_at TEXT
        )
        """
    )
    return conn


def create_takedown_request(
    event_id: str,
    event_name: str,
    filename: str,
    requester_name: str = "",
    requester_email: str = "",
    reason: str = "",
) -> dict:
    req_id = str(uuid.uuid4())
    now = _now_iso()
    record = {
        "id": req_id,
        "event_id": event_id,
        "event_name": event_name,
        "filename": filename,
        "requester_name": requester_name[:120],
        "requester_email": requester_email[:160],
        "reason": reason[:500],
        "status": "pending",
        "created_at": now,
        "resolved_at": None,
    }

    sb = get_supabase()
    if sb is not None:
        try:
            sb.table("takedown_requests").insert(record).execute()
            return record
        except Exception:
            pass

    conn = _get_sqlite()
    conn.execute(
        """
        INSERT INTO takedown_requests (
            id, event_id, event_name, filename,
            requester_name, requester_email, reason,
            status, created_at, resolved_at
        )
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            record["id"],
            record["event_id"],
            record["event_name"],
            record["filename"],
            record["requester_name"],
            record["requester_email"],
            record["reason"],
            record["status"],
            record["created_at"],
            record["resolved_at"],
        ),
    )
    conn.commit()
    conn.close()
    return record


def list_takedown_requests(status: str | None = None) -> list[dict]:
    sb = get_supabase()
    if sb is not None:
        try:
            q = sb.table("takedown_requests").select("*").order("created_at", desc=True)
            if status:
                q = q.eq("status", status)
            return q.execute().data or []
        except Exception:
            pass

    conn = _get_sqlite()
    if status:
        rows = conn.execute(
            "SELECT * FROM takedown_requests WHERE status = ? ORDER BY created_at DESC",
            (status,),
        ).fetchall()
    else:
        rows = conn.execute(
            "SELECT * FROM takedown_requests ORDER BY created_at DESC"
        ).fetchall()
    conn.close()
    return [dict(r) for r in rows]


def get_takedown_request(request_id: str) -> dict | None:
    sb = get_supabase()
    if sb is not None:
        try:
            rows = (
                sb.table("takedown_requests")
                .select("*")
                .eq("id", request_id)
                .limit(1)
                .execute()
                .data
                or []
            )
            return rows[0] if rows else None
        except Exception:
            pass

    conn = _get_sqlite()
    row = conn.execute(
        "SELECT * FROM takedown_requests WHERE id = ?", (request_id,)
    ).fetchone()
    conn.close()
    return dict(row) if row else None


def has_pending_takedown(event_id: str, filename: str) -> bool:
    for item in list_takedown_requests(status="pending"):
        if item.get("event_id") == event_id and item.get("filename") == filename:
            return True
    return False


def update_takedown_status(request_id: str, status: str) -> dict | None:
    now = _now_iso()
    sb = get_supabase()
    if sb is not None:
        try:
            sb.table("takedown_requests").update(
                {"status": status, "resolved_at": now}
            ).eq("id", request_id).execute()
            return get_takedown_request(request_id)
        except Exception:
            pass

    conn = _get_sqlite()
    conn.execute(
        "UPDATE takedown_requests SET status = ?, resolved_at = ? WHERE id = ?",
        (status, now, request_id),
    )
    conn.commit()
    conn.close()
    return get_takedown_request(request_id)
