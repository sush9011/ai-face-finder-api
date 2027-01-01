from services.runtime_state_service import get_job_progress, set_job_progress


def start_sync(event_id, total=0):
    set_job_progress(
        "sync",
        event_id,
        {
            "status": "Syncing",
            "total": int(total),
            "completed": 0,
            "current_file": "",
            "percentage": 0,
            "error": None,
        },
    )


def update_sync_progress(event_id, completed, total, current_file=""):
    percentage = round((completed / total) * 100, 1) if total > 0 else 0
    set_job_progress(
        "sync",
        event_id,
        {
            "status": "Syncing",
            "total": int(total),
            "completed": int(completed),
            "current_file": current_file,
            "percentage": percentage,
            "error": None,
        },
    )


def complete_sync(event_id, total):
    set_job_progress(
        "sync",
        event_id,
        {
            "status": "Ready",
            "total": int(total),
            "completed": int(total),
            "current_file": "",
            "percentage": 100,
            "error": None,
        },
    )


def fail_sync(event_id, error):
    prev = get_job_progress("sync", event_id) or {}
    prev.update({
        "status": "Error",
        "error": str(error),
    })
    set_job_progress("sync", event_id, prev)


def get_sync_progress(event_id):
    return get_job_progress("sync", event_id) or {
        "status": "Ready",
        "total": 0,
        "completed": 0,
        "current_file": "",
        "percentage": 0,
        "error": None,
    }
