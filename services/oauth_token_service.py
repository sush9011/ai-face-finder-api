from __future__ import annotations

import base64
import hashlib
import json
import os
import sqlite3
from datetime import datetime, timezone

from services.supabase_client import get_supabase

DATABASE_PATH = os.path.join("data", "ai_face_finder.db")
PROVIDER_KEY = "google_drive"


def _get_fernet():
    secret = os.environ.get("OAUTH_ENCRYPTION_KEY") or os.environ.get("FLASK_SECRET_KEY")
    if not secret:
        raise RuntimeError("FLASK_SECRET_KEY is required to encrypt OAuth tokens.")
    digest = hashlib.sha256(secret.encode("utf-8")).digest()
    fernet_key = base64.urlsafe_b64encode(digest)
    from cryptography.fernet import Fernet

    return Fernet(fernet_key)


def _encrypt_payload(data: dict) -> str:
    raw = json.dumps(data).encode("utf-8")
    return _get_fernet().encrypt(raw).decode("utf-8")


def _decrypt_payload(token: str) -> dict | None:
    if not token:
        return None
    try:
        decrypted = _get_fernet().decrypt(token.encode("utf-8"))
        return json.loads(decrypted.decode("utf-8"))
    except Exception:
        return None


def _get_sqlite():
    os.makedirs("data", exist_ok=True)
    conn = sqlite3.connect(DATABASE_PATH)
    conn.row_factory = sqlite3.Row
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS oauth_tokens (
            provider TEXT PRIMARY KEY,
            email TEXT,
            encrypted_payload TEXT NOT NULL,
            updated_at TEXT NOT NULL
        )
        """
    )
    return conn


def save_google_credentials(credentials_dict: dict):
    now = datetime.now(timezone.utc).isoformat()
    email = credentials_dict.get("email")
    encrypted = _encrypt_payload(credentials_dict)

    sb = get_supabase()
    if sb is not None:
        sb.table("oauth_tokens").upsert(
            {
                "provider": PROVIDER_KEY,
                "email": email,
                "encrypted_payload": encrypted,
                "updated_at": now,
            },
            on_conflict="provider",
        ).execute()
        return

    conn = _get_sqlite()
    conn.execute(
        """
        INSERT INTO oauth_tokens (provider, email, encrypted_payload, updated_at)
        VALUES (?, ?, ?, ?)
        ON CONFLICT(provider) DO UPDATE SET
            email = excluded.email,
            encrypted_payload = excluded.encrypted_payload,
            updated_at = excluded.updated_at
        """,
        (PROVIDER_KEY, email, encrypted, now),
    )
    conn.commit()
    conn.close()


def load_google_credentials() -> dict | None:
    sb = get_supabase()
    if sb is not None:
        response = (
            sb.table("oauth_tokens")
            .select("encrypted_payload")
            .eq("provider", PROVIDER_KEY)
            .limit(1)
            .execute()
        )
        rows = response.data or []
        if not rows:
            return None
        return _decrypt_payload(rows[0].get("encrypted_payload", ""))

    conn = _get_sqlite()
    row = conn.execute(
        "SELECT encrypted_payload FROM oauth_tokens WHERE provider = ?",
        (PROVIDER_KEY,),
    ).fetchone()
    conn.close()
    if not row:
        return None
    return _decrypt_payload(row["encrypted_payload"])


def delete_google_credentials():
    sb = get_supabase()
    if sb is not None:
        sb.table("oauth_tokens").delete().eq("provider", PROVIDER_KEY).execute()
        return

    conn = _get_sqlite()
    conn.execute("DELETE FROM oauth_tokens WHERE provider = ?", (PROVIDER_KEY,))
    conn.commit()
    conn.close()
