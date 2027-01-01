import os

_client = None
_checked = False


def get_supabase():
    """
    Returns a configured Supabase client when SUPABASE_URL and
    SUPABASE_SERVICE_ROLE_KEY are present in the environment.
    Returns None otherwise so the app falls back to local SQLite cleanly.
    """
    global _client, _checked

    if _checked:
        return _client

    _checked = True
    url = (os.environ.get("SUPABASE_URL") or "").strip()
    key = (
        os.environ.get("SUPABASE_SERVICE_ROLE_KEY")
        or os.environ.get("SUPABASE_SECRET_KEY")
        or ""
    ).strip()

    if not url or not key:
        _client = None
        return None

    try:
        from supabase import create_client

        _client = create_client(url, key)
    except Exception as exc:
        print(f"Supabase client initialization failed (falling back to SQLite): {exc}")
        _client = None

    return _client


def is_supabase_enabled() -> bool:
    return get_supabase() is not None
