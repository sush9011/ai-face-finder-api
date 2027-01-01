from __future__ import annotations

import io
import os
import uuid

from google.auth.transport.requests import Request as GoogleAuthRequest
from google.oauth2.credentials import Credentials
from googleapiclient.discovery import build
from googleapiclient.http import MediaIoBaseDownload

from services.image_pipeline import ensure_thumbnail
from services.oauth_token_service import save_google_credentials
from utils.file_utils import allowed_file, safe_replace
from utils.sync_progress import (
    complete_sync,
    fail_sync,
    start_sync,
    update_sync_progress,
)

SCOPES = [
    "https://www.googleapis.com/auth/drive.readonly",
    "https://www.googleapis.com/auth/userinfo.email",
    "openid",
]

FOLDER_MIME = "application/vnd.google-apps.folder"


def get_drive_service(token_data):
    credentials = Credentials(
        token=token_data["token"],
        refresh_token=token_data.get("refresh_token"),
        token_uri=token_data["token_uri"],
        client_id=token_data["client_id"],
        client_secret=token_data["client_secret"],
        scopes=token_data.get("scopes", SCOPES),
    )

    if credentials.expired and credentials.refresh_token:
        credentials.refresh(GoogleAuthRequest())
        try:
            save_google_credentials({
                **token_data,
                "token": credentials.token,
                "refresh_token": credentials.refresh_token or token_data.get("refresh_token"),
            })
        except Exception:
            pass

    return build("drive", "v3", credentials=credentials)


def get_event_folders(token_data):
    service = get_drive_service(token_data)
    folders = []
    page_token = None

    while True:
        response = (
            service.files()
            .list(
                q=f"mimeType = '{FOLDER_MIME}' and trashed = false",
                spaces="drive",
                fields="nextPageToken, files(id,name,createdTime,modifiedTime)",
                orderBy="modifiedTime desc",
                pageSize=200,
                pageToken=page_token,
            )
            .execute()
        )
        folders.extend(response.get("files", []))
        page_token = response.get("nextPageToken")
        if not page_token:
            break

    return folders


def _list_folder_recursive(service, folder_id: str, visited: set[str] | None = None):
    """
    Recursively lists all supported image files inside a Google Drive folder
    and all its nested subfolders, handling pagination via nextPageToken.
    """
    if visited is None:
        visited = set()
    if folder_id in visited:
        return []
    visited.add(folder_id)

    collected = []
    page_token = None

    while True:
        response = (
            service.files()
            .list(
                q=f"'{folder_id}' in parents and trashed = false",
                spaces="drive",
                fields="nextPageToken, files(id,name,mimeType,size)",
                pageSize=1000,
                pageToken=page_token,
            )
            .execute()
        )

        for item in response.get("files", []):
            mime = item.get("mimeType", "")
            name = os.path.basename(item.get("name", ""))
            if mime == FOLDER_MIME:
                collected.extend(_list_folder_recursive(service, item["id"], visited))
            elif mime.startswith("image/") and allowed_file(name):
                collected.append(item)

        page_token = response.get("nextPageToken")
        if not page_token:
            break

    return collected


def sync_drive_folder(
    token_data,
    folder_id,
    destination_folder,
    event_id=None,
):
    service = get_drive_service(token_data)
    os.makedirs(destination_folder, exist_ok=True)

    image_files = _list_folder_recursive(service, folder_id)
    total = len(image_files)

    if event_id:
        start_sync(event_id, total)

    # Detect duplicate basenames across cameras/subfolders so nothing is overwritten
    name_counts: dict[str, int] = {}
    for drive_file in image_files:
        base = os.path.basename(drive_file.get("name", ""))
        key = base.lower()
        name_counts[key] = name_counts.get(key, 0) + 1

    synced_files = []
    expected_filenames: set[str] = set()

    try:
        for completed, drive_file in enumerate(image_files, start=1):
            raw_name = os.path.basename(drive_file.get("name", ""))
            if not raw_name or not allowed_file(raw_name):
                continue

            if name_counts.get(raw_name.lower(), 0) > 1:
                short_id = str(drive_file.get("id", ""))[:8]
                filename = f"{short_id}_{raw_name}"
            else:
                filename = raw_name

            expected_filenames.add(filename)
            file_path = os.path.join(destination_folder, filename)

            if event_id:
                update_sync_progress(
                    event_id=event_id,
                    completed=completed - 1,
                    total=total,
                    current_file=filename,
                )

            remote_size = int(drive_file.get("size") or 0)
            needs_download = (
                not os.path.exists(file_path)
                or (remote_size > 0 and os.path.getsize(file_path) != remote_size)
            )

            if needs_download:
                request = service.files().get_media(fileId=drive_file["id"])
                tmp_path = f"{file_path}.{uuid.uuid4().hex[:6]}.part"
                try:
                    with io.FileIO(tmp_path, "wb") as file_handle:
                        downloader = MediaIoBaseDownload(file_handle, request)
                        done = False
                        while not done:
                            _, done = downloader.next_chunk()
                    safe_replace(tmp_path, file_path)
                except Exception:
                    if os.path.exists(tmp_path):
                        try:
                            os.remove(tmp_path)
                        except OSError:
                            pass
                    raise

            if event_id:
                try:
                    ensure_thumbnail(event_id, filename)
                except Exception:
                    pass

            synced_files.append(filename)

            if event_id:
                update_sync_progress(
                    event_id=event_id,
                    completed=completed,
                    total=total,
                    current_file=filename,
                )

        # Remove local photos that were deleted from Google Drive
        removed_count = 0
        for existing in os.listdir(destination_folder):
            if not allowed_file(existing):
                continue
            if existing not in expected_filenames:
                existing_path = os.path.join(destination_folder, existing)
                if os.path.isfile(existing_path):
                    os.remove(existing_path)
                    removed_count += 1

        photo_count = sum(
            1
            for filename in os.listdir(destination_folder)
            if os.path.isfile(os.path.join(destination_folder, filename))
            and allowed_file(filename)
        )

        if event_id:
            complete_sync(event_id, total)

        return {
            "photo_count": photo_count,
            "synced_files": synced_files,
            "removed_count": removed_count,
        }

    except Exception as exc:
        if event_id:
            fail_sync(event_id, str(exc))
        raise
