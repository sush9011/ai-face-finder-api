import os
import threading
import numpy as np
from PIL import Image, ImageOps

# Configurable face engine:
#   "insightface" -> RetinaFace + ArcFace (buffalo_l via ONNX Runtime, 4-5x faster)
#   "deepface"    -> DeepFace Facenet512 + RetinaFace/MTCNN/OpenCV
PREFERRED_ENGINE = os.environ.get("FACE_ENGINE", "insightface").strip().lower()
INSIGHTFACE_MODEL = os.environ.get("INSIGHTFACE_MODEL", "buffalo_l").strip()
PRIMARY_DETECTOR = os.environ.get("FACE_DETECTOR_BACKEND", "retinaface")
FALLBACK_DETECTORS = ("mtcnn", "opencv")

MIN_FACE_SIZE_PX = int(os.environ.get("MIN_FACE_SIZE_PX", "36"))
MIN_FACE_CONFIDENCE = float(os.environ.get("MIN_FACE_CONFIDENCE", "0.45"))

_engine_lock = threading.Lock()
_insightface_app = None
_insightface_failed = False
_active_engine_label: str | None = None

_detector_lock = threading.Lock()
_resolved_detector: str | None = None


def _load_bgr_image(image_path: str) -> np.ndarray:
    """
    Loads an image with Pillow, applies EXIF orientation (fixes sideways phone/DSLR shots),
    and returns a BGR uint8 numpy array suitable for InsightFace/OpenCV.
    """
    with Image.open(image_path) as img:
        img = ImageOps.exif_transpose(img)
        if img.mode != "RGB":
            img = img.convert("RGB")
        rgb = np.asarray(img, dtype=np.uint8)
    # Convert RGB -> BGR
    return rgb[:, :, ::-1].copy()


def _get_insightface_app():
    global _insightface_app, _insightface_failed, _active_engine_label

    if _insightface_app is not None:
        return _insightface_app
    if _insightface_failed:
        return None

    with _engine_lock:
        if _insightface_app is not None:
            return _insightface_app
        if _insightface_failed:
            return None

        try:
            import onnxruntime as ort
            from insightface.app import FaceAnalysis

            available = ort.get_available_providers()
            providers = [
                p
                for p in (
                    "CUDAExecutionProvider",
                    "DmlExecutionProvider",
                    "CPUExecutionProvider",
                )
                if p in available
            ] or ["CPUExecutionProvider"]

            app = FaceAnalysis(name=INSIGHTFACE_MODEL, providers=providers)
            ctx_id = 0 if "CUDAExecutionProvider" in providers else -1
            app.prepare(ctx_id=ctx_id, det_size=(640, 640))

            _insightface_app = app
            _active_engine_label = f"insightface:{INSIGHTFACE_MODEL} ({providers[0]})"
            return _insightface_app
        except Exception as exc:
            print(f"InsightFace initialization failed (falling back to DeepFace): {exc}")
            _insightface_failed = True
            return None


def _candidate_detectors() -> list[str]:
    if _resolved_detector:
        return [_resolved_detector]
    return [PRIMARY_DETECTOR] + [
        b for b in FALLBACK_DETECTORS if b != PRIMARY_DETECTOR
    ]


def _represent_deepface(image_path: str):
    global _resolved_detector, _active_engine_label
    from deepface import DeepFace

    last_error = None
    for backend in _candidate_detectors():
        try:
            results = DeepFace.represent(
                img_path=image_path,
                model_name="Facenet512",
                detector_backend=backend,
                enforce_detection=True,
            )
            if _resolved_detector is None:
                with _detector_lock:
                    _resolved_detector = backend
            _active_engine_label = f"deepface:Facenet512 ({backend})"
            return results
        except ValueError as exc:
            if "face could not be detected" in str(exc).lower():
                if _resolved_detector is None:
                    with _detector_lock:
                        _resolved_detector = backend
                raise
            last_error = exc
        except Exception as exc:
            last_error = exc

    if last_error:
        raise last_error
    return []


def _extract_insightface_records(
    image_path: str, filter_small: bool = True
) -> list[dict]:
    app = _get_insightface_app()
    if app is None:
        return []

    bgr = _load_bgr_image(image_path)
    faces = app.get(bgr)
    records: list[dict] = []

    for face in faces:
        embedding = getattr(face, "normed_embedding", None)
        if embedding is None:
            embedding = getattr(face, "embedding", None)
        if embedding is None:
            continue

        conf = float(getattr(face, "det_score", 1.0))
        if filter_small and conf < MIN_FACE_CONFIDENCE:
            continue

        bbox_arr = getattr(face, "bbox", None)
        bbox = None
        if bbox_arr is not None and len(bbox_arr) >= 4:
            x1, y1, x2, y2 = [int(round(v)) for v in bbox_arr[:4]]
            w = max(0, x2 - x1)
            h = max(0, y2 - y1)
            if filter_small and w > 0 and h > 0 and min(w, h) < MIN_FACE_SIZE_PX:
                continue
            bbox = {"x": max(0, x1), "y": max(0, y1), "w": w, "h": h}

        records.append({
            "embedding": np.asarray(embedding, dtype="float32").tolist(),
            "bbox": bbox,
            "confidence": conf,
        })

    return records


def get_active_face_engine() -> str:
    if _active_engine_label:
        return _active_engine_label
    if PREFERRED_ENGINE == "insightface" and not _insightface_failed:
        return f"insightface:{INSIGHTFACE_MODEL}"
    return f"deepface:Facenet512 ({PRIMARY_DETECTOR})"


def generate_face_records(image_path: str, filter_small: bool = True) -> list[dict]:
    """
    Detect faces and return structured records with 512-d embedding,
    bounding box (x, y, w, h), and confidence.
    Uses InsightFace (buffalo_l) when enabled & available, falling back to DeepFace.
    """
    if PREFERRED_ENGINE == "insightface":
        app = _get_insightface_app()
        if app is not None:
            return _extract_insightface_records(image_path, filter_small=filter_small)

    results = _represent_deepface(image_path)
    records: list[dict] = []

    for item in results:
        embedding = item.get("embedding")
        if not embedding:
            continue

        area = item.get("facial_area") or {}
        w = int(area.get("w") or 0)
        h = int(area.get("h") or 0)
        if filter_small and w > 0 and h > 0 and min(w, h) < MIN_FACE_SIZE_PX:
            continue

        bbox = (
            {
                "x": int(area.get("x") or 0),
                "y": int(area.get("y") or 0),
                "w": w,
                "h": h,
            }
            if w > 0 and h > 0
            else None
        )
        records.append({
            "embedding": embedding,
            "bbox": bbox,
            "confidence": float(item.get("face_confidence") or 1.0),
        })

    return records


def generate_embeddings(image_path: str):
    """
    Detect all faces and generate a 512-d embedding for each face.
    """
    return [rec["embedding"] for rec in generate_face_records(image_path, filter_small=False)]


def generate_embedding(image_path: str):
    """
    Generate embedding for a single-face guest selfie.
    """
    embeddings = generate_embeddings(image_path)

    if not embeddings:
        raise ValueError("No face detected in the uploaded image.")

    if len(embeddings) > 1:
        raise ValueError(
            "Multiple faces detected. Please upload a photo containing only your face."
        )

    return embeddings[0]
