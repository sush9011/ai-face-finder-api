import json
import os
import secrets
import sqlite3
import time
import uuid
from datetime import datetime, timezone

from services.supabase_client import get_supabase

DATABASE_PATH = os.path.join("data", "ai_face_finder.db")
DEFAULT_LOCK_TTL_SECONDS = 60 * 60 * 2  # 2-hour crash-recovery safety TTL

_sqlite_initialized = False


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _get_sqlite() -> sqlite3.Connection:
    global _sqlite_initialized
    os.makedirs("data", exist_ok=True)
    conn = sqlite3.connect(DATABASE_PATH, timeout=15.0, isolation_level=None)
    conn.row_factory = sqlite3.Row

    if not _sqlite_initialized:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS revoked_tokens (
                jti TEXT PRIMARY KEY,
                expires_at REAL NOT NULL
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS job_progress (
                job_key TEXT PRIMARY KEY,
                payload TEXT NOT NULL,
                updated_at TEXT NOT NULL
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS event_locks (
                event_id TEXT PRIMARY KEY,
                owner TEXT NOT NULL,
                expires_at REAL NOT NULL
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS search_sessions (
                sid TEXT PRIMARY KEY,
                payload TEXT NOT NULL,
                expires_at REAL NOT NULL
            )
            """
        )
        _sqlite_initialized = True

    return conn


# =====================================================
# 1. Persistent Revoked Admin Tokens
# =====================================================

def revoke_token_jti(jti: str, expires_at: float):
    if not jti:
        return
    sb = get_supabase()
    if sb is not None:
        try:
            sb.table("revoked_tokens").upsert(
                {"jti": jti, "expires_at": float(expires_at)},
                on_conflict="jti",
            ).execute()
            return
        except Exception:
            pass

    conn = _get_sqlite()
    try:
        conn.execute("DELETE FROM revoked_tokens WHERE expires_at < ?", (time.time(),))
        conn.execute(
            """
            INSERT INTO revoked_tokens (jti, expires_at)
            VALUES (?, ?)
            ON CONFLICT(jti) DO UPDATE SET expires_at = excluded.expires_at
            """,
            (jti, float(expires_at)),
        )
    finally:
        conn.close()


def is_token_revoked(jti: str) -> bool:
    if not jti:
        return False
    now = time.time()
    sb = get_supabase()
    if sb is not None:
        try:
            rows = (
                sb.table("revoked_tokens")
                .select("expires_at")
                .eq("jti", jti)
                .limit(1)
                .execute()
                .data
                or []
            )
            if not rows:
                return False
            return float(rows[0].get("expires_at", 0)) >= now
        except Exception:
            pass

    conn = _get_sqlite()
    try:
        row = conn.execute(
            "SELECT expires_at FROM revoked_tokens WHERE jti = ?", (jti,)
        ).fetchone()
        if not row:
            return False
        if float(row["expires_at"]) < now:
            conn.execute("DELETE FROM revoked_tokens WHERE jti = ?", (jti,))
            return False
        return True
    finally:
        conn.close()


# =====================================================
# 2. Persistent Sync & Index Job Progress
# =====================================================

def set_job_progress(job_type: str, event_id: str, payload: dict):
    job_key = f"{job_type}:{event_id}"
    serialized = json.dumps(payload)
    now = _now_iso()

    sb = get_supabase()
    if sb is not None:
        try:
            sb.table("job_progress").upsert(
                {
                    "job_key": job_key,
                    "payload": serialized,
                    "updated_at": now,
                },
                on_conflict="job_key",
            ).execute()
            return
        except Exception:
            pass

    conn = _get_sqlite()
    try:
        conn.execute(
            """
            INSERT INTO job_progress (job_key, payload, updated_at)
            VALUES (?, ?, ?)
            ON CONFLICT(job_key) DO UPDATE SET
                payload = excluded.payload,
                updated_at = excluded.updated_at
            """,
            (job_key, serialized, now),
        )
    finally:
        conn.close()


def get_job_progress(job_type: str, event_id: str) -> dict | None:
    job_key = f"{job_type}:{event_id}"
    sb = get_supabase()
    if sb is not None:
        try:
            rows = (
                sb.table("job_progress")
                .select("payload")
                .eq("job_key", job_key)
                .limit(1)
                .execute()
                .data
                or []
            )
            if rows and rows[0].get("payload"):
                return json.loads(rows[0]["payload"])
            return None
        except Exception:
            pass

    conn = _get_sqlite()
    try:
        row = conn.execute(
            "SELECT payload FROM job_progress WHERE job_key = ?", (job_key,)
        ).fetchone()
        if not row:
            return None
        return json.loads(row["payload"])
    except Exception:
        return None
    finally:
        conn.close()


def delete_job_progress(job_type: str, event_id: str):
    job_key = f"{job_type}:{event_id}"
    sb = get_supabase()
    if sb is not None:
        try:
            sb.table("job_progress").delete().eq("job_key", job_key).execute()
            return
        except Exception as exc:
            print(f"[runtime_state] Supabase delete_job_progress failed: {exc}")

    conn = _get_sqlite()
    try:
        conn.execute("DELETE FROM job_progress WHERE job_key = ?", (job_key,))
    finally:
        conn.close()


# =====================================================
# 3. Cross-Process / Multi-Worker Event Locks (with TTL)
# =====================================================

def acquire_event_lock(
    event_id: str,
    owner: str,
    ttl_seconds: int = DEFAULT_LOCK_TTL_SECONDS,
) -> bool:
    now = time.time()
    expires_at = now + ttl_seconds

    sb = get_supabase()
    if sb is not None:
        try:
            sb.table("event_locks").delete().eq("event_id", event_id).lt(
                "expires_at", now
            ).execute()
            sb.table("event_locks").insert(
                {
                    "event_id": event_id,
                    "owner": owner,
                    "expires_at": expires_at,
                }
            ).execute()
            return True
        except Exception as exc:
            # Primary-key conflict means another worker holds the active lock
            msg = str(exc).lower()
            if "duplicate" in msg or "unique" in msg or "23505" in msg:
                return False
            # Fall back to SQLite only if table doesn't exist yet

    conn = _get_sqlite()
    try:
        conn.execute("BEGIN IMMEDIATE")
        conn.execute(
            "DELETE FROM event_locks WHERE event_id = ? AND expires_at < ?",
            (event_id, now),
        )
        cursor = conn.execute(
            """
            INSERT OR IGNORE INTO event_locks (event_id, owner, expires_at)
            VALUES (?, ?, ?)
            """,
            (event_id, owner, expires_at),
        )
        conn.execute("COMMIT")
        return cursor.rowcount == 1
    except Exception:
        try:
            conn.execute("ROLLBACK")
        except Exception:
            pass
        return False
    finally:
        conn.close()


def release_event_lock(event_id: str, owner: str):
    sb = get_supabase()
    if sb is not None:
        try:
            sb.table("event_locks").delete().eq("event_id", event_id).eq(
                "owner", owner
            ).execute()
            return
        except Exception:
            pass

    conn = _get_sqlite()
    try:
        conn.execute(
            "DELETE FROM event_locks WHERE event_id = ? AND owner = ?",
            (event_id, owner),
        )
    finally:
        conn.close()


def clear_all_event_locks():
    """
    Clears any stale event locks left behind after a server restart or crash.
    """
    sb = get_supabase()
    if sb is not None:
        try:
            sb.table("event_locks").delete().neq("event_id", "").execute()
        except Exception:
            pass

    conn = _get_sqlite()
    try:
        conn.execute("DELETE FROM event_locks")
    finally:
        conn.close()


class DistributedEventLock:
    """
    Drop-in replacement for threading.Lock scoped to an event_id,
    backed by SQLite/Supabase so it works across multiple Gunicorn/Waitress workers.
    """

    def __init__(self, event_id: str, ttl_seconds: int = DEFAULT_LOCK_TTL_SECONDS):
        self.event_id = str(event_id)
        self.ttl_seconds = ttl_seconds
        self._owner = f"{os.getpid()}:{uuid.uuid4().hex}"

    def acquire(self, blocking: bool = False) -> bool:
        if not blocking:
            return acquire_event_lock(self.event_id, self._owner, self.ttl_seconds)

        while True:
            if acquire_event_lock(self.event_id, self._owner, self.ttl_seconds):
                return True
            time.sleep(0.25)

    def release(self):
        release_event_lock(self.event_id, self._owner)


# =====================================================
# 4. Persistent Search Result Sessions (24h TTL)
# =====================================================

DEFAULT_SEARCH_SESSION_TTL = 60 * 60 * 24  # 24 hours


def save_search_session(
    payload: dict, ttl_seconds: int = DEFAULT_SEARCH_SESSION_TTL
) -> str:
    sid = secrets.token_urlsafe(18)
    expires_at = time.time() + ttl_seconds
    serialized = json.dumps(payload)

    sb = get_supabase()
    if sb is not None:
        try:
            sb.table("search_sessions").insert(
                {
                    "sid": sid,
                    "payload": serialized,
                    "expires_at": expires_at,
                }
            ).execute()
            return sid
        except Exception:
            pass

    conn = _get_sqlite()
    try:
        conn.execute("DELETE FROM search_sessions WHERE expires_at < ?", (time.time(),))
        conn.execute(
            """
            INSERT INTO search_sessions (sid, payload, expires_at)
            VALUES (?, ?, ?)
            """,
            (sid, serialized, expires_at),
        )
    finally:
        conn.close()
    return sid


def load_search_session(sid: str) -> dict | None:
    if not sid:
        return None
    now = time.time()

    sb = get_supabase()
    if sb is not None:
        try:
            rows = (
                sb.table("search_sessions")
                .select("payload, expires_at")
                .eq("sid", sid)
                .limit(1)
                .execute()
                .data
                or []
            )
            if not rows:
                return None
            if float(rows[0].get("expires_at", 0)) < now:
                return None
            return json.loads(rows[0]["payload"])
        except Exception:
            pass

    conn = _get_sqlite()
    try:
        row = conn.execute(
            "SELECT payload, expires_at FROM search_sessions WHERE sid = ?",
            (sid,),
        ).fetchone()
        if not row:
            return None
        if float(row["expires_at"]) < now:
            conn.execute("DELETE FROM search_sessions WHERE sid = ?", (sid,))
            return None
        return json.loads(row["payload"])
    except Exception:
        return None
    finally:
        conn.close()
