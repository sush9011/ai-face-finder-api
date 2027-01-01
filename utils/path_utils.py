from __future__ import annotations

import os
import uuid

EVENTS_BASE_DIR = os.path.realpath(os.path.join("data", "events"))


def validate_event_id(event_id: str) -> str:
    """
    Strictly validates event_id as a canonical UUID string to prevent path traversal.
    """
    if not isinstance(event_id, str):
        raise ValueError("Invalid event ID.")
    cleaned = event_id.strip()
    try:
        parsed = uuid.UUID(cleaned)
    except ValueError as exc:
        raise ValueError("Invalid event ID format.") from exc
    if str(parsed) != cleaned.lower():
        raise ValueError("Invalid event ID format.")
    return str(parsed)


def get_safe_event_dir(event_id: str, *subpaths: str) -> str:
    safe_id = validate_event_id(event_id)
    os.makedirs(EVENTS_BASE_DIR, exist_ok=True)
    target = os.path.realpath(os.path.join(EVENTS_BASE_DIR, safe_id, *subpaths))
    if os.path.commonpath([EVENTS_BASE_DIR, target]) != EVENTS_BASE_DIR:
        raise ValueError("Resolved path escapes events directory.")
    return target


def get_safe_event_file(event_id: str, filename: str) -> tuple[str, str]:
    images_dir = get_safe_event_dir(event_id, "images")
    safe_name = os.path.basename(str(filename or ""))
    if not safe_name or safe_name in (".", ".."):
        raise ValueError("Invalid filename.")
    target = os.path.realpath(os.path.join(images_dir, safe_name))
    if os.path.commonpath([images_dir, target]) != images_dir:
        raise ValueError("Resolved file path escapes event images directory.")
    return images_dir, safe_name
