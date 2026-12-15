from django.db import IntegrityError, transaction
from django.utils import timezone

from scheduler.models import PostLog, ScheduledPostRun
from scheduler.services.drive import list_folder_files, validate_target_drive_folder
from scheduler.services.locks import process_lock
from scheduler.services.publishing import (
    PLATFORM_TERMINAL_LOG_STATUSES,
    PublishingError,
    _active_platforms,
    get_daily_slots,
)


def _require_ready_target(target):
    if not target.is_active or not target.credential.is_active:
        raise PublishingError("Enable this profile and its Meta credential before scheduling.")
    if not target.drive_folder_id or not _active_platforms(target):
        raise PublishingError("Link a Drive folder and at least one social account first.")
    validate_target_drive_folder(target)


def schedulable_videos(target):
    _require_ready_target(target)
    files = list_folder_files(target.drive_folder_id)
    return [file for file in files if file.get("id") and file.get("mimeType", "").startswith("video/")]


def schedule_video(target, file, scheduled_for):
    with process_lock("due-post-tick") as acquired:
        if not acquired:
            raise PublishingError("The scheduler is publishing right now. Try saving again shortly.")
        with transaction.atomic():
            current = type(target).objects.select_for_update().select_related("credential").get(pk=target.pk)
            _require_ready_target(current)
            if current.drive_folder_id != target.drive_folder_id:
                raise PublishingError("The Drive folder changed. Refresh this page and select the video again.")
            if scheduled_for <= timezone.now():
                raise PublishingError("Choose a time in the future.")
            if scheduled_for in get_daily_slots(current, scheduled_for):
                raise PublishingError("This time already has a recurring slot. Choose another time.")

            file_id = file["id"]
            if current.scheduled_runs.filter(drive_file_id=file_id).exclude(
                status__in=ScheduledPostRun.TERMINAL_STATUSES
            ).exists():
                raise PublishingError("This video is already assigned to a queued post.")
            terminal = set(current.post_logs.filter(
                drive_file_id=file_id, status__in=PLATFORM_TERMINAL_LOG_STATUSES
            ).values_list("platform", flat=True))
            if set(_active_platforms(current)) <= terminal:
                raise PublishingError("This video already has a final result on all linked platforms.")

            try:
                with transaction.atomic():
                    return current.scheduled_runs.create(
                        scheduled_for=scheduled_for, is_manual=True, is_control_scheduled=True, drive_file_id=file_id,
                        drive_file_name=file.get("name", "")[:255], drive_mime_type=file["mimeType"][:120],
                    )
            except IntegrityError as exc:
                raise PublishingError("A post already uses this time. Choose another time.") from exc
