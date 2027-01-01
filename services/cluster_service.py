import json
import os
import faiss
import numpy as np
from PIL import Image, ImageOps

from utils.file_utils import allowed_file, safe_replace
from utils.path_utils import get_safe_event_dir

DEFAULT_CLUSTER_THRESHOLD = 0.62
AVATAR_SIZE = (180, 180)


class _UnionFind:
    def __init__(self, n: int):
        self.parent = list(range(n))

    def find(self, x: int) -> int:
        while self.parent[x] != x:
            self.parent[x] = self.parent[self.parent[x]]
            x = self.parent[x]
        return x

    def union(self, a: int, b: int):
        ra, rb = self.find(a), self.find(b)
        if ra != rb:
            if ra < rb:
                self.parent[rb] = ra
            else:
                self.parent[ra] = rb


def _generate_face_avatar(
    event_id: str,
    person_id: str,
    filename: str,
    bbox: dict | None,
) -> str | None:
    images_dir = get_safe_event_dir(event_id, "images")
    avatars_dir = get_safe_event_dir(event_id, "avatars")
    os.makedirs(avatars_dir, exist_ok=True)

    src_path = os.path.join(images_dir, filename)
    if not os.path.isfile(src_path):
        return None

    avatar_filename = f"{person_id}.webp"
    avatar_path = os.path.join(avatars_dir, avatar_filename)

    try:
        with Image.open(src_path) as img:
            img = ImageOps.exif_transpose(img)
            if img.mode != "RGB":
                img = img.convert("RGB")
            iw, ih = img.size

            if bbox and bbox.get("w") and bbox.get("h"):
                x = int(bbox["x"])
                y = int(bbox["y"])
                w = int(bbox["w"])
                h = int(bbox["h"])
                # Add generous portrait padding around the face
                pad_x = int(w * 0.35)
                pad_y = int(h * 0.40)
                left = max(0, x - pad_x)
                top = max(0, y - pad_y)
                right = min(iw, x + w + pad_x)
                bottom = min(ih, y + h + pad_y)
                cropped = img.crop((left, top, right, bottom))
            else:
                # Center-top square fallback for legacy indexes without bbox
                side = min(iw, ih)
                left = (iw - side) // 2
                top = max(0, (ih - side) // 4)
                cropped = img.crop((left, top, left + side, top + side))

            cropped = ImageOps.fit(cropped, AVATAR_SIZE, Image.Resampling.LANCZOS)
            tmp = f"{avatar_path}.tmp"
            cropped.save(tmp, format="WEBP", quality=80)
            safe_replace(tmp, avatar_path)
            return avatar_filename
    except Exception:
        return None


def _load_existing_labels(people_path: str) -> list[dict]:
    if not os.path.isfile(people_path):
        return []
    try:
        with open(people_path, "r", encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data, list):
            return [p for p in data if p.get("name")]
    except Exception:
        pass
    return []


def cluster_event_faces(
    event_id: str,
    threshold: float = DEFAULT_CLUSTER_THRESHOLD,
) -> list[dict]:
    """
    Clusters all indexed faces in an event using FAISS range_search + Union-Find.
    Preserves previously assigned VIP names when photo memberships overlap.
    """
    index_folder = get_safe_event_dir(event_id, "index")
    index_path = os.path.join(index_folder, "faces.index")
    metadata_path = os.path.join(index_folder, "metadata.json")
    people_path = os.path.join(index_folder, "people.json")

    if not (os.path.isfile(index_path) and os.path.isfile(metadata_path)):
        return []

    index = faiss.read_index(index_path)
    with open(metadata_path, "r", encoding="utf-8") as f:
        metadata = json.load(f)

    n = min(index.ntotal, len(metadata))
    if n == 0:
        return []

    # Reconstruct all normalized vectors from FAISS IndexFlatIP
    vectors = np.vstack([index.reconstruct(i) for i in range(n)]).astype("float32")
    faiss.normalize_L2(vectors)

    lims, _dists, indices = index.range_search(vectors, float(threshold))

    uf = _UnionFind(n)
    for i in range(n):
        start, end = int(lims[i]), int(lims[i + 1])
        for j in indices[start:end]:
            jj = int(j)
            if 0 <= jj < n and jj != i:
                uf.union(i, jj)

    # Group face indices by cluster root
    groups: dict[int, list[int]] = {}
    for i in range(n):
        root = uf.find(i)
        groups.setdefault(root, []).append(i)

    # Load previous named people so VIP tags survive reclustering
    prev_named = _load_existing_labels(people_path)

    raw_clusters = []
    for face_indices in groups.values():
        unique_photos: list[str] = []
        seen_photos: set[str] = set()
        best_rep = None
        best_area = -1

        for idx in face_indices:
            item = metadata[idx]
            fname = item.get("filename")
            if fname and fname not in seen_photos:
                seen_photos.add(fname)
                unique_photos.append(fname)

            bbox = item.get("bbox")
            area = (int(bbox["w"]) * int(bbox["h"])) if bbox and bbox.get("w") else 0
            if best_rep is None or area > best_area:
                best_rep = item
                best_area = area

        raw_clusters.append({
            "photos": sorted(unique_photos),
            "photo_set": seen_photos,
            "face_count": len(face_indices),
            "rep": best_rep,
        })

    # Sort by most appearances first (VIPs / speakers / main subjects at top)
    raw_clusters.sort(key=lambda c: (-len(c["photos"]), -c["face_count"]))

    people: list[dict] = []
    used_prev: set[int] = set()

    for idx, cluster in enumerate(raw_clusters, start=1):
        person_id = f"person_{idx}"
        matched_name = ""

        # Preserve previous VIP name if >= 40% of photos overlap
        best_overlap = 0.0
        best_prev_idx = -1
        for p_idx, prev in enumerate(prev_named):
            if p_idx in used_prev:
                continue
            prev_set = set(prev.get("photos") or [])
            if not prev_set:
                continue
            overlap = len(cluster["photo_set"] & prev_set) / max(
                1, min(len(cluster["photo_set"]), len(prev_set))
            )
            if overlap >= 0.4 and overlap > best_overlap:
                best_overlap = overlap
                best_prev_idx = p_idx

        if best_prev_idx != -1:
            used_prev.add(best_prev_idx)
            matched_name = str(prev_named[best_prev_idx].get("name", "")).strip()

        rep = cluster["rep"] or {}
        avatar_file = None
        if rep.get("filename"):
            avatar_file = _generate_face_avatar(
                event_id=event_id,
                person_id=person_id,
                filename=rep["filename"],
                bbox=rep.get("bbox"),
            )

        people.append({
            "id": person_id,
            "name": matched_name,
            "photo_count": len(cluster["photos"]),
            "face_count": cluster["face_count"],
            "avatar_file": avatar_file,
            "representative_photo": rep.get("filename"),
            "photos": cluster["photos"],
        })

    tmp = f"{people_path}.tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(people, f, indent=2)
    safe_replace(tmp, people_path)

    return people


def get_event_people(event_id: str) -> list[dict]:
    index_folder = get_safe_event_dir(event_id, "index")
    index_path = os.path.join(index_folder, "faces.index")
    people_path = os.path.join(index_folder, "people.json")

    if not os.path.isfile(index_path):
        return []

    if os.path.isfile(people_path) and os.path.getmtime(people_path) >= os.path.getmtime(index_path):
        try:
            with open(people_path, "r", encoding="utf-8") as f:
                data = json.load(f)
            if isinstance(data, list):
                return data
        except Exception:
            pass

    return cluster_event_faces(event_id)


def rename_event_person(event_id: str, person_id: str, name: str) -> dict | None:
    index_folder = get_safe_event_dir(event_id, "index")
    people_path = os.path.join(index_folder, "people.json")

    people = get_event_people(event_id)
    updated_person = None
    clean_name = str(name or "").strip()

    for person in people:
        if person.get("id") == person_id:
            person["name"] = clean_name
            updated_person = person
            break

    if updated_person is None:
        return None

    tmp = f"{people_path}.tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(people, f, indent=2)
    safe_replace(tmp, people_path)

    return updated_person
