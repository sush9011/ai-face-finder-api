from __future__ import annotations

from collections import OrderedDict
import json
import os
import threading
import faiss
import numpy as np

from services.face_service import generate_embedding
from utils.path_utils import get_safe_event_dir

SIMILARITY_THRESHOLD = 0.45
MAX_CACHED_EVENTS = 16
MAX_SEARCH_CANDIDATES = 2000

_cache_lock = threading.Lock()
_index_cache: OrderedDict[str, tuple[float, float, faiss.Index, list[dict]]] = (
    OrderedDict()
)


def invalidate_event_cache(event_id: str):
    with _cache_lock:
        _index_cache.pop(event_id, None)


def _get_cached_index(event_id: str, index_path: str, metadata_path: str):
    index_mtime = os.path.getmtime(index_path)
    meta_mtime = os.path.getmtime(metadata_path)

    with _cache_lock:
        cached = _index_cache.get(event_id)
        if cached and cached[0] == index_mtime and cached[1] == meta_mtime:
            _index_cache.move_to_end(event_id)
            return cached[2], cached[3]

    index = faiss.read_index(index_path)
    with open(metadata_path, "r", encoding="utf-8") as file:
        metadata = json.load(file)

    with _cache_lock:
        _index_cache[event_id] = (index_mtime, meta_mtime, index, metadata)
        _index_cache.move_to_end(event_id)
        while len(_index_cache) > MAX_CACHED_EVENTS:
            _index_cache.popitem(last=False)

    return index, metadata


def _search_event_with_vector(
    event_id: str,
    query_vector: np.ndarray,
    threshold: float = SIMILARITY_THRESHOLD,
):
    index_folder = get_safe_event_dir(event_id, "index")
    index_path = os.path.join(index_folder, "faces.index")
    metadata_path = os.path.join(index_folder, "metadata.json")

    if not os.path.exists(index_path):
        raise FileNotFoundError(f"FAISS index not found: {index_path}")

    if not os.path.exists(metadata_path):
        raise FileNotFoundError(f"Metadata not found: {metadata_path}")

    index, metadata = _get_cached_index(event_id, index_path, metadata_path)

    if index.ntotal == 0:
        return []

    # Exact inner-product range search returns every face >= threshold
    # without an arbitrary top-K cap (important for 10k+ face institute events).
    try:
        lims, distances_arr, indices_arr = index.range_search(
            query_vector, float(threshold)
        )
        start, end = int(lims[0]), int(lims[1])
        distances = distances_arr[start:end]
        indices = indices_arr[start:end]
    except Exception:
        k = min(index.ntotal, MAX_SEARCH_CANDIDATES)
        d_mat, i_mat = index.search(query_vector, k)
        distances = d_mat[0]
        indices = i_mat[0]

    photo_matches: dict[str, float] = {}

    for distance, index_id in zip(distances, indices):
        if index_id == -1 or index_id >= len(metadata):
            continue

        similarity = float(distance)
        if similarity < threshold:
            continue

        filename = metadata[index_id]["filename"]
        if filename not in photo_matches or similarity > photo_matches[filename]:
            photo_matches[filename] = similarity

    results = [
        {"filename": filename, "similarity": similarity}
        for filename, similarity in photo_matches.items()
    ]
    results.sort(key=lambda item: item["similarity"], reverse=True)
    return results


def search_event(
    event_id: str,
    query_image: str,
    threshold: float = SIMILARITY_THRESHOLD,
):
    """
    Search an event for all photos containing the queried person's face.
    Uses an in-memory LRU cache for FAISS indexes and range_search.
    """
    if not os.path.exists(query_image):
        raise FileNotFoundError(f"Query image not found: {query_image}")

    embedding = generate_embedding(query_image)
    query_vector = np.array([embedding], dtype="float32")
    faiss.normalize_L2(query_vector)

    return _search_event_with_vector(event_id, query_vector, threshold)


def search_events_batch(
    events: list[dict],
    query_image: str,
    threshold: float = SIMILARITY_THRESHOLD,
):
    """
    Computes the guest selfie embedding ONCE and searches across multiple events.
    """
    if not os.path.exists(query_image):
        raise FileNotFoundError(f"Query image not found: {query_image}")

    embedding = generate_embedding(query_image)
    query_vector = np.array([embedding], dtype="float32")
    faiss.normalize_L2(query_vector)

    combined = []
    for ev in events:
        ev_id = ev.get("id")
        if not ev_id:
            continue
        try:
            matches = _search_event_with_vector(ev_id, query_vector, threshold)
        except FileNotFoundError:
            continue
        except Exception as exc:
            print(f"[search] Skipping event {ev_id} during batch search: {exc}")
            continue

        for match in matches:
            combined.append({
                "event_id": ev_id,
                "event_name": ev.get("name", ""),
                "event_date": ev.get("date", ""),
                "allow_download": bool(ev.get("allow_download", True)),
                "filename": match["filename"],
                "similarity": match["similarity"],
            })

    combined.sort(key=lambda item: item["similarity"], reverse=True)
    return combined
