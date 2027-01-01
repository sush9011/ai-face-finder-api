import os
import shutil

from models.event import get_events
from utils.path_utils import get_safe_event_dir


def _dir_size(path: str) -> int:
    if not os.path.isdir(path):
        return 0
    total = 0
    for root, _dirs, files in os.walk(path):
        for fname in files:
            try:
                total += os.path.getsize(os.path.join(root, fname))
            except OSError:
                pass
    return total


def get_storage_analytics() -> dict:
    events = get_events()
    per_event = []
    grand_originals = 0
    grand_cache = 0
    grand_index = 0

    for ev in events:
        ev_id = ev.get("id")
        if not ev_id:
            continue
        try:
            originals = _dir_size(get_safe_event_dir(ev_id, "images"))
            thumbs = _dir_size(get_safe_event_dir(ev_id, "thumbs"))
            previews = _dir_size(get_safe_event_dir(ev_id, "previews"))
            avatars = _dir_size(get_safe_event_dir(ev_id, "avatars"))
            index_bytes = _dir_size(get_safe_event_dir(ev_id, "index"))
        except ValueError:
            continue

        cache_bytes = thumbs + previews + avatars
        total_bytes = originals + cache_bytes + index_bytes

        grand_originals += originals
        grand_cache += cache_bytes
        grand_index += index_bytes

        per_event.append({
            "event_id": ev_id,
            "name": ev.get("name", ""),
            "photo_count": int(ev.get("photo_count", 0)),
            "face_count": int(ev.get("face_count", 0)),
            "originals_bytes": originals,
            "cache_bytes": cache_bytes,
            "index_bytes": index_bytes,
            "total_bytes": total_bytes,
        })

    per_event.sort(key=lambda item: item["total_bytes"], reverse=True)

    return {
        "total_bytes": grand_originals + grand_cache + grand_index,
        "originals_bytes": grand_originals,
        "cache_bytes": grand_cache,
        "index_bytes": grand_index,
        "events": per_event,
    }


def clear_event_media_cache(event_id: str) -> int:
    """
    Removes generated thumbs and previews for an event (they regenerate lazily on demand).
    Returns bytes freed.
    """
    freed = 0
    for sub in ("thumbs", "previews"):
        folder = get_safe_event_dir(event_id, sub)
        if os.path.isdir(folder):
            freed += _dir_size(folder)
            shutil.rmtree(folder, ignore_errors=True)
    return freed
