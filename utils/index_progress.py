from services.runtime_state_service import (
    DistributedEventLock,
    get_job_progress,
    set_job_progress,
)


def get_event_lock(event_id: str) -> DistributedEventLock:
    return DistributedEventLock(event_id)


def start_index_progress(event_id: str, total: int):
    set_job_progress(
        "index",
        event_id,
        {
            "status": "Indexing",
            "total": int(total),
            "completed": 0,
            "faces_detected": 0,
            "current_file": "",
            "percentage": 0,
            "error": None,
        },
    )


def update_index_progress(
    event_id: str,
    completed: int,
    total: int,
    faces_detected: int,
    current_file: str = "",
):
    percentage = int(round((completed / total) * 100)) if total > 0 else 0
    percentage = max(0, min(100, percentage))
    set_job_progress(
        "index",
        event_id,
        {
            "status": "Indexing",
            "total": int(total),
            "completed": int(completed),
            "faces_detected": int(faces_detected),
            "current_file": current_file,
            "percentage": percentage,
            "error": None,
        },
    )


def complete_index_progress(event_id: str, total: int, faces_detected: int):
    set_job_progress(
        "index",
        event_id,
        {
            "status": "Ready",
            "total": int(total),
            "completed": int(total),
            "faces_detected": int(faces_detected),
            "current_file": "",
            "percentage": 100,
            "error": None,
        },
    )


def fail_index_progress(event_id: str, error_message: str):
    prev = get_job_progress("index", event_id) or {}
    set_job_progress(
        "index",
        event_id,
        {
            "status": "Error",
            "total": int(prev.get("total", 0)),
            "completed": int(prev.get("completed", 0)),
            "faces_detected": int(prev.get("faces_detected", 0)),
            "current_file": "",
            "percentage": int(prev.get("percentage", 0)),
            "error": str(error_message),
        },
    )


def get_index_progress(event_id: str) -> dict | None:
    return get_job_progress("index", event_id)
