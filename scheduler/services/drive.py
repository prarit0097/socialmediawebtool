from __future__ import annotations

import re
from io import BytesIO
from pathlib import Path

from django.conf import settings


FOLDER_PATTERNS = [
    re.compile(r"/folders/([a-zA-Z0-9_-]+)"),
    re.compile(r"[?&]id=([a-zA-Z0-9_-]+)"),
]


class DriveConfigError(Exception):
    pass


DRIVE_FILE_FIELDS = "id,name,mimeType,size,modifiedTime,md5Checksum"
DRIVE_LIST_FILE_FIELDS = f"{DRIVE_FILE_FIELDS},createdTime,webViewLink,webContentLink"
DRIVE_FOLDER_FIELDS = "id,name,mimeType"


def extract_drive_folder_id(value: str) -> str:
    value = (value or "").strip()
    if not value:
        return ""
    for pattern in FOLDER_PATTERNS:
        match = pattern.search(value)
        if match:
            return match.group(1)
    return value


def validate_target_drive_folder(target, folder_id=None):
    allowed_folders = settings.GOOGLE_DRIVE_OWNER_FOLDERS
    if not allowed_folders:
        return
    username = target.owner.get_username() if target.owner_id else ""
    configured = {value.strip() for value in allowed_folders.get(username, "").split(",")}
    if (target.drive_folder_id if folder_id is None else folder_id) not in configured:
        raise DriveConfigError("This Google Drive folder is not assigned to this workspace.")


def get_drive_service():
    service_account_file = settings.GOOGLE_SERVICE_ACCOUNT_FILE
    if not service_account_file:
        raise DriveConfigError("GOOGLE_SERVICE_ACCOUNT_FILE is not configured.")
    if not Path(service_account_file).exists():
        raise DriveConfigError("Configured Google service account file does not exist.")

    from google.oauth2 import service_account
    from googleapiclient.discovery import build

    credentials = service_account.Credentials.from_service_account_file(
        service_account_file,
        scopes=["https://www.googleapis.com/auth/drive.readonly"],
    )
    return build("drive", "v3", credentials=credentials, cache_discovery=False)


def get_drive_file_metadata(file_id: str) -> dict:
    service = get_drive_service()
    return (
        service.files()
        .get(
            fileId=file_id,
            fields=DRIVE_FILE_FIELDS,
            supportsAllDrives=True,
        )
        .execute()
    )


def get_drive_folder_metadata(folder_id: str) -> dict:
    folder_id = extract_drive_folder_id(folder_id)
    if not folder_id:
        raise DriveConfigError("Google Drive folder ID is required.")

    service = get_drive_service()
    try:
        return (
            service.files()
            .get(
                fileId=folder_id,
                fields=DRIVE_FOLDER_FIELDS,
                supportsAllDrives=True,
            )
            .execute()
        )
    except Exception as exc:
        raise DriveConfigError(
            "Google Drive folder is not accessible to the service account. "
            "Share the folder with the service account email shown on this page, then retry."
        ) from exc


def download_drive_file(file_id: str) -> bytes:
    service = get_drive_service()
    request = service.files().get_media(fileId=file_id, supportsAllDrives=True)
    from googleapiclient.http import MediaIoBaseDownload

    buffer = BytesIO()
    downloader = MediaIoBaseDownload(buffer, request)
    done = False
    while not done:
        _, done = downloader.next_chunk()
    return buffer.getvalue()


def download_drive_file_to_path(file_id: str, destination_path: str | Path) -> int:
    service = get_drive_service()
    request = service.files().get_media(fileId=file_id, supportsAllDrives=True)
    from googleapiclient.http import MediaIoBaseDownload

    path = Path(destination_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("wb") as handle:
        downloader = MediaIoBaseDownload(handle, request)
        done = False
        while not done:
            _, done = downloader.next_chunk()
    return path.stat().st_size


def list_folder_files(folder_id: str) -> list[dict]:
    folder_id = extract_drive_folder_id(folder_id)
    if not folder_id:
        raise DriveConfigError("Google Drive folder ID is required.")

    service = get_drive_service()
    try:
        service.files().get(fileId=folder_id, fields=DRIVE_FOLDER_FIELDS, supportsAllDrives=True).execute()
    except Exception as exc:
        raise DriveConfigError(
            "Google Drive folder is not accessible to the service account. "
            "Share the folder with the service account email shown on this page, then retry."
        ) from exc

    files = []
    page_token = None
    while True:
        response = (
            service.files()
            .list(
                q=f"'{folder_id}' in parents and trashed = false",
                fields=f"nextPageToken,files({DRIVE_LIST_FILE_FIELDS})",
                orderBy="createdTime",
                pageSize=1000,
                pageToken=page_token,
                corpora="allDrives",
                supportsAllDrives=True,
                includeItemsFromAllDrives=True,
            )
            .execute()
        )
        files.extend(response.get("files", []))
        page_token = response.get("nextPageToken")
        if not page_token:
            break
    return files


def is_publishable_media(file_obj: dict) -> bool:
    mime_type = file_obj.get("mimeType", "")
    return mime_type.startswith("image/") or mime_type.startswith("video/")


def find_caption_file(files: list[dict]) -> dict | None:
    for file_obj in files:
        if file_obj.get("name", "").lower() == "caption.txt":
            return file_obj
    return None


def get_public_media_urls(file_obj: dict) -> list[str]:
    file_id = file_obj.get("id", "")
    if not file_id:
        raise DriveConfigError("Drive file is missing an ID.")
    urls = [
        f"https://drive.googleusercontent.com/uc?id={file_id}&export=download",
        file_obj.get("webContentLink", ""),
        f"https://drive.google.com/uc?export=download&id={file_id}",
    ]
    return [url for url in urls if url]


def get_publishable_file_url(file_obj: dict) -> str:
    file_id = file_obj.get("id", "")
    if not file_id:
        raise DriveConfigError("Drive file is missing an ID.")
    return get_public_media_urls(file_obj)[0]
