import os
import time

ALLOWED_EXTENSIONS = {
    "jpg",
    "jpeg",
    "png",
    "webp",
}


def allowed_file(filename: str) -> bool:
    if "." not in filename:
        return False

    extension = filename.rsplit(".", 1)[1].lower()

    return extension in ALLOWED_EXTENSIONS


def safe_replace(src: str, dst: str, retries: int = 6) -> None:
    """
    Windows-safe atomic file replace with short backoff retries to handle
    transient WinError 32 locks (Windows Defender / concurrent image readers).
    """
    delay = 0.1
    for attempt in range(retries):
        try:
            os.replace(src, dst)
            return
        except PermissionError:
            if attempt == retries - 1:
                try:
                    if os.path.exists(src):
                        os.remove(src)
                except OSError:
                    pass
                raise
            time.sleep(delay)
            delay = min(1.5, delay * 2)