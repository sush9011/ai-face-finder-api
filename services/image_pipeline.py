import hashlib
import os
from PIL import Image, ImageDraw, ImageFont, ImageOps

from utils.file_utils import allowed_file, safe_replace
from utils.path_utils import get_safe_event_dir, get_safe_event_file

THUMB_MAX_SIZE = (480, 480)
THUMB_QUALITY = 76
PREVIEW_MAX_SIZE = (1600, 1600)
PREVIEW_QUALITY = 82


def _watermark_key(enabled: bool, text: str) -> str:
    if not enabled:
        return "clean"
    label = (text or "Institute Photo Gallery").strip()
    digest = hashlib.sha1(label.encode("utf-8")).hexdigest()[:8]
    return f"wm_{digest}"


def _apply_watermark(image: Image.Image, text: str) -> Image.Image:
    label = (text or "Institute Photo Gallery").strip()
    base = image.convert("RGBA")
    overlay = Image.new("RGBA", base.size, (0, 0, 0, 0))
    draw = ImageDraw.Draw(overlay)

    width, height = base.size
    font_size = max(18, int(min(width, height) * 0.036))

    font = None
    for candidate in (
        "arial.ttf",
        "DejaVuSans-Bold.ttf",
        "DejaVuSans.ttf",
        "segoeui.ttf",
    ):
        try:
            font = ImageFont.truetype(candidate, font_size)
            break
        except Exception:
            continue
    if font is None:
        font = ImageFont.load_default()

    bbox = draw.textbbox((0, 0), label, font=font)
    text_w = bbox[2] - bbox[0]
    text_h = bbox[3] - bbox[1]

    # Subtle center watermark
    cx = max(12, (width - text_w) // 2)
    cy = max(12, (height - text_h) // 2)
    draw.text((cx + 2, cy + 2), label, font=font, fill=(0, 0, 0, 65))
    draw.text((cx, cy), label, font=font, fill=(255, 255, 255, 95))

    # Crisp bottom-right badge watermark
    pad_x = max(14, int(width * 0.025))
    pad_y = max(12, int(height * 0.022))
    rx = max(12, width - text_w - pad_x)
    ry = max(12, height - text_h - pad_y)
    draw.rectangle(
        [rx - 10, ry - 6, rx + text_w + 10, ry + text_h + 6],
        fill=(15, 17, 21, 125),
    )
    draw.text((rx, ry), label, font=font, fill=(255, 255, 255, 220))

    combined = Image.alpha_composite(base, overlay)
    return combined.convert("RGB")


def ensure_thumbnail(event_id: str, filename: str) -> str:
    """
    Returns the path to a 480px WebP thumbnail for an event image,
    generating it lazily if missing or outdated.
    """
    images_dir, safe_name = get_safe_event_file(event_id, filename)
    src_path = os.path.join(images_dir, safe_name)
    if not os.path.isfile(src_path):
        raise FileNotFoundError(f"Source image not found: {safe_name}")

    thumbs_dir = get_safe_event_dir(event_id, "thumbs")
    os.makedirs(thumbs_dir, exist_ok=True)
    thumb_name = f"{safe_name}.webp"
    thumb_path = os.path.join(thumbs_dir, thumb_name)

    if os.path.isfile(thumb_path) and os.path.getmtime(thumb_path) >= os.path.getmtime(src_path):
        return thumb_path

    tmp_path = f"{thumb_path}.tmp"
    with Image.open(src_path) as img:
        img = ImageOps.exif_transpose(img)
        if img.mode not in ("RGB", "RGBA"):
            img = img.convert("RGB")
        img.thumbnail(THUMB_MAX_SIZE, Image.Resampling.LANCZOS)
        img.save(tmp_path, format="WEBP", quality=THUMB_QUALITY, method=4)
    safe_replace(tmp_path, thumb_path)
    return thumb_path


def ensure_preview(
    event_id: str,
    filename: str,
    watermark_enabled: bool = False,
    watermark_text: str = "",
) -> str:
    """
    Returns the path to a 1600px WebP preview (optionally watermarked),
    generating it lazily if missing or outdated.
    """
    images_dir, safe_name = get_safe_event_file(event_id, filename)
    src_path = os.path.join(images_dir, safe_name)
    if not os.path.isfile(src_path):
        raise FileNotFoundError(f"Source image not found: {safe_name}")

    previews_dir = get_safe_event_dir(event_id, "previews")
    os.makedirs(previews_dir, exist_ok=True)
    wm_key = _watermark_key(watermark_enabled, watermark_text)
    preview_name = f"{wm_key}_{safe_name}.webp"
    preview_path = os.path.join(previews_dir, preview_name)

    if os.path.isfile(preview_path) and os.path.getmtime(preview_path) >= os.path.getmtime(src_path):
        return preview_path

    tmp_path = f"{preview_path}.tmp"
    with Image.open(src_path) as img:
        img = ImageOps.exif_transpose(img)
        if img.mode not in ("RGB", "RGBA"):
            img = img.convert("RGB")
        img.thumbnail(PREVIEW_MAX_SIZE, Image.Resampling.LANCZOS)
        if watermark_enabled:
            img = _apply_watermark(img, watermark_text)
        elif img.mode == "RGBA":
            img = img.convert("RGB")
        img.save(tmp_path, format="WEBP", quality=PREVIEW_QUALITY, method=4)
    safe_replace(tmp_path, preview_path)
    return preview_path


def generate_event_thumbnails(event_id: str) -> int:
    """
    Pre-generates WebP thumbnails for all images in an event folder.
    """
    images_dir = get_safe_event_dir(event_id, "images")
    if not os.path.isdir(images_dir):
        return 0

    generated = 0
    for filename in os.listdir(images_dir):
        if not allowed_file(filename):
            continue
        file_path = os.path.join(images_dir, filename)
        if not os.path.isfile(file_path):
            continue
        try:
            ensure_thumbnail(event_id, filename)
            generated += 1
        except Exception as exc:
            print(f"Thumbnail generation failed for {filename}: {exc}")

    return generated
