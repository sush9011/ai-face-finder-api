from __future__ import annotations

import json
import os
import faiss
import numpy as np

from services.face_service import generate_face_records
from utils.file_utils import allowed_file, safe_replace
from utils.index_progress import (
    complete_index_progress,
    fail_index_progress,
    start_index_progress,
    update_index_progress,
)
from utils.path_utils import get_safe_event_dir

EMBEDDING_DIMENSION = 512


def _file_signature(file_path: str) -> dict:
    stat = os.stat(file_path)
    return {
        "size": int(stat.st_size),
        "mtime": round(float(stat.st_mtime), 3),
    }


def _clear_index_artifacts(index_folder: str):
    for name in ("faces.index", "metadata.json", "indexed_files.json", "people.json"):
        path = os.path.join(index_folder, name)
        if os.path.isfile(path):
            try:
                os.remove(path)
            except OSError:
                pass


def _load_existing_index(index_folder: str):
    index_path = os.path.join(index_folder, "faces.index")
    metadata_path = os.path.join(index_folder, "metadata.json")
    manifest_path = os.path.join(index_folder, "indexed_files.json")

    if not (os.path.exists(index_path) and os.path.exists(metadata_path)):
        return None, [], {}

    try:
        old_index = faiss.read_index(index_path)
        with open(metadata_path, "r", encoding="utf-8") as file:
            old_metadata = json.load(file)
        old_manifest = {}
        if os.path.exists(manifest_path):
            with open(manifest_path, "r", encoding="utf-8") as file:
                old_manifest = json.load(file)
        if old_index.ntotal != len(old_metadata):
            return None, [], {}
        return old_index, old_metadata, old_manifest
    except Exception:
        return None, [], {}


def build_event_index(
    event_id: str,
    force_rebuild: bool = False,
    reindex_mode: str = "incremental",
    target_filenames: list[str] | None = None,
):
    """
    Incrementally builds/updates the FAISS index for an event:
    - reindex_mode="incremental" / "unindexed": reuses all unchanged files in manifest
    - reindex_mode="unfaced": reuses unchanged files that have >=1 face, retries 0-face & new files
    - target_filenames: forces re-detection only on the specified filenames
    - force_rebuild=True: rescans every image from scratch
    - Handles 0 images or 0 detected faces cleanly by clearing stale index artifacts.
    """
    image_folder = get_safe_event_dir(event_id, "images")
    index_folder = get_safe_event_dir(event_id, "index")
    os.makedirs(index_folder, exist_ok=True)

    if not os.path.exists(image_folder):
        _clear_index_artifacts(index_folder)
        empty_index = faiss.IndexFlatIP(EMBEDDING_DIMENSION)
        try:
            from services.search_service import invalidate_event_cache

            invalidate_event_cache(event_id)
        except Exception:
            pass
        complete_index_progress(event_id, 0, 0)
        return empty_index, []

    images = sorted(
        filename
        for filename in os.listdir(image_folder)
        if os.path.isfile(os.path.join(image_folder, filename))
        and allowed_file(filename)
    )

    if not images:
        _clear_index_artifacts(index_folder)
        empty_index = faiss.IndexFlatIP(EMBEDDING_DIMENSION)
        try:
            from services.search_service import invalidate_event_cache

            invalidate_event_cache(event_id)
        except Exception:
            pass
        complete_index_progress(event_id, 0, 0)
        return empty_index, []

    total_images = len(images)
    start_index_progress(event_id, total_images)

    try:
        old_index, old_metadata, old_manifest = (
            (None, [], {}) if force_rebuild else _load_existing_index(index_folder)
        )

        target_set = (
            {os.path.basename(str(f)) for f in target_filenames if f}
            if target_filenames
            else None
        )

        old_by_file: dict[str, list[dict]] = {}
        for item in old_metadata:
            fname = item.get("filename")
            if fname:
                old_by_file.setdefault(fname, []).append(item)

        new_index = faiss.IndexFlatIP(EMBEDDING_DIMENSION)
        new_metadata = []
        new_manifest: dict[str, dict] = {}
        total_faces = 0

        for completed, filename in enumerate(images, start=1):
            image_path = os.path.join(image_folder, filename)
            sig = _file_signature(image_path)

            update_index_progress(
                event_id=event_id,
                completed=completed - 1,
                total=total_images,
                faces_detected=total_faces,
                current_file=filename,
            )

            reused_items = old_by_file.get(filename, [])
            is_unchanged = (
                old_index is not None
                and filename in old_manifest
                and old_manifest[filename] == sig
            )
            must_rescan = (
                (target_set is not None and filename in target_set)
                or (reindex_mode == "unfaced" and len(reused_items) == 0)
            )

            if is_unchanged and not must_rescan:
                for item in reused_items:
                    old_idx = int(item["index"])
                    vec = np.array(
                        [old_index.reconstruct(old_idx)],
                        dtype="float32",
                    )
                    new_index.add(vec)
                    new_metadata.append({
                        "index": new_index.ntotal - 1,
                        "filename": filename,
                        "face_number": item.get("face_number", 0),
                        "bbox": item.get("bbox"),
                        "confidence": item.get("confidence", 1.0),
                    })
                    total_faces += 1
                new_manifest[filename] = sig
            else:
                try:
                    records = generate_face_records(image_path, filter_small=True)
                    for face_number, rec in enumerate(records):
                        vector = np.array([rec["embedding"]], dtype="float32")
                        faiss.normalize_L2(vector)
                        new_index.add(vector)
                        new_metadata.append({
                            "index": new_index.ntotal - 1,
                            "filename": filename,
                            "face_number": face_number,
                            "bbox": rec.get("bbox"),
                            "confidence": rec.get("confidence", 1.0),
                        })
                        total_faces += 1
                    # Detection succeeded (even if 0 faces found) -> mark as indexed
                    new_manifest[filename] = sig
                except ValueError as exc:
                    msg = str(exc).lower()
                    if "face could not be detected" in msg or "no face" in msg:
                        # Genuine 0-face photo -> safe to mark as indexed
                        new_manifest[filename] = sig
                    else:
                        print(f"[index] Face detection error for {filename}: {exc}")
                except Exception as exc:
                    # Transient / I/O / decode error: do NOT mark as indexed so retry picks it up
                    print(f"[index] Transient failure for {filename} (will retry): {exc}")

            update_index_progress(
                event_id=event_id,
                completed=completed,
                total=total_images,
                faces_detected=total_faces,
                current_file=filename,
            )

        manifest_path = os.path.join(index_folder, "indexed_files.json")
        manifest_tmp = f"{manifest_path}.tmp"
        with open(manifest_tmp, "w", encoding="utf-8") as file:
            json.dump(new_manifest, file, indent=2)
        safe_replace(manifest_tmp, manifest_path)

        if new_index.ntotal == 0:
            # Remove stale index & metadata so searches don't return deleted faces
            for stale_name in ("faces.index", "metadata.json", "people.json"):
                stale_path = os.path.join(index_folder, stale_name)
                if os.path.isfile(stale_path):
                    try:
                        os.remove(stale_path)
                    except OSError:
                        pass
        else:
            index_path = os.path.join(index_folder, "faces.index")
            index_tmp = f"{index_path}.tmp"
            faiss.write_index(new_index, index_tmp)
            safe_replace(index_tmp, index_path)

            metadata_path = os.path.join(index_folder, "metadata.json")
            metadata_tmp = f"{metadata_path}.tmp"
            with open(metadata_tmp, "w", encoding="utf-8") as file:
                json.dump(new_metadata, file, indent=2)
            safe_replace(metadata_tmp, metadata_path)

        try:
            from services.search_service import invalidate_event_cache

            invalidate_event_cache(event_id)
        except Exception:
            pass

        complete_index_progress(event_id, total_images, total_faces)
        return new_index, new_metadata

    except Exception as exc:
        fail_index_progress(event_id, str(exc))
        raise
