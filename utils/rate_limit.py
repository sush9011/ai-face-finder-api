import threading
import time
from collections import deque
from functools import wraps

from flask import jsonify, request


class SlidingWindowRateLimiter:
    """
    Thread-safe in-memory sliding-window rate limiter.
    Zero external dependencies; supports reverse-proxy client IP headers.
    """

    def __init__(self):
        self._lock = threading.Lock()
        self._buckets: dict[str, deque[float]] = {}
        self._last_gc = time.monotonic()

    def _gc(self, now: float, max_window: int):
        # Periodically prune idle keys so memory stays bounded
        if now - self._last_gc < 300:
            return
        self._last_gc = now
        cutoff = now - max(max_window, 600)
        stale = [k for k, q in self._buckets.items() if not q or q[-1] < cutoff]
        for k in stale:
            self._buckets.pop(k, None)

    def check(self, key: str, limit: int, window_seconds: int) -> tuple[bool, int]:
        """
        Records a hit if allowed.
        Returns (allowed, retry_after_seconds).
        """
        now = time.monotonic()
        cutoff = now - window_seconds

        with self._lock:
            self._gc(now, window_seconds)
            q = self._buckets.get(key)
            if q is None:
                q = deque()
                self._buckets[key] = q

            while q and q[0] <= cutoff:
                q.popleft()

            if len(q) >= limit:
                retry_after = max(1, int(window_seconds - (now - q[0])) + 1)
                return False, retry_after

            q.append(now)
            return True, 0


_limiter = SlidingWindowRateLimiter()


def get_client_ip() -> str:
    forwarded = request.headers.get("X-Forwarded-For", "")
    if forwarded:
        first = forwarded.split(",")[0].strip()
        if first:
            return first
    real_ip = request.headers.get("X-Real-IP", "").strip()
    if real_ip:
        return real_ip
    return request.remote_addr or "unknown"


def rate_limit(
    limit: int,
    window_seconds: int,
    scope: str,
    *,
    key_suffix_fn=None,
    skip_if_admin: bool = False,
):
    """
    Decorator enforcing `limit` requests per `window_seconds` per client IP.
    """
    def decorator(fn):
        @wraps(fn)
        def wrapper(*args, **kwargs):
            if skip_if_admin:
                from utils.auth_utils import is_admin_authenticated

                if is_admin_authenticated():
                    return fn(*args, **kwargs)

            ip = get_client_ip()
            suffix = ""
            if callable(key_suffix_fn):
                try:
                    suffix = f":{key_suffix_fn(*args, **kwargs)}"
                except Exception:
                    suffix = ""

            bucket_key = f"{scope}:{ip}{suffix}"
            allowed, retry_after = _limiter.check(bucket_key, limit, window_seconds)

            if not allowed:
                msg = (
                    f"Too many requests. Please wait {retry_after} "
                    f"second{'s' if retry_after != 1 else ''} and try again."
                )
                response = jsonify({
                    "success": False,
                    "error": msg,
                    "message": msg,
                    "retry_after": retry_after,
                })
                response.status_code = 429
                response.headers["Retry-After"] = str(retry_after)
                return response

            return fn(*args, **kwargs)

        return wrapper

    return decorator
