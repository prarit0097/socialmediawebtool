from __future__ import annotations

from datetime import datetime, timedelta
import os
from pathlib import Path
import re
import time
import uuid

import requests
from django.conf import settings
from django.db import IntegrityError, transaction
from django.db.models import F, Max, Q
from django.utils import timezone

from scheduler.models import PostLog, PublishingTarget, ScheduledPostRun, SocialAccount
from scheduler.services.ai import AIServiceError, build_ai_caption_for_media
from scheduler.services.cache import build_public_asset_url, ensure_cached_asset, get_cached_public_urls
from scheduler.services.compliance import FACEBOOK_PHOTO_MAX_BYTES, evaluate_publish_readiness
from scheduler.services.diagnostics import build_rejection_diagnostics
from scheduler.services.drive import (
    DriveConfigError,
    download_drive_file,
    find_caption_file,
    get_public_media_urls,
    is_publishable_media,
    list_folder_files,
    validate_target_drive_folder,
)
from scheduler.services.proxy import build_proxy_urls, is_public_base_ready
from scheduler.services.locks import process_lock
from scheduler.services.multipart import MultipartUpload


class PublishingError(Exception):
    pass


class PublishUncertain(PublishingError):
    """The server may have accepted the write before the response was lost."""


class MediaHeld(PublishingError):
    """A platform/file has been skipped and is available for review."""


FACEBOOK_UNCERTAIN = "Facebook publish unconfirmed"
FACEBOOK_RETRY_APPROVED = "Retry approved after checking the live page."


class PublishBackoff(PublishingError):
    def __init__(self, message: str, retry_at=None):
        super().__init__(message)
        self.retry_at = retry_at


class InstagramContainerError(PublishingError):
    def __init__(self, message: str, container_id: str = ""):
        super().__init__(message)
        self.container_id = container_id


RATE_LIMIT_MARKERS = (
    "application request limit reached",
    "rate limit",
    "too many calls",
    "calls to this api have exceeded",
)
TRANSIENT_BACKOFF_MARKERS = (
    "authorization error",
    "media id is not available",
    "not available",
    "not ready",
    "not finished",
    "processing",
    "processing timed out",
    "meta request failed after retries",
    "binary upload failed",
    "timeout",
    "temporarily unavailable",
    "instagram status polling failed after container creation",
    "instagram container publish state is uncertain",
)
AUTH_FATAL_MARKERS = (
    "error validating access token",
    "session has been invalidated",
    "invalid oauth access token",
    "access token has expired",
)
CONTENT_EXHAUSTED_MARKERS = (
    "all unique media files",
    "no publishable image or video files",
)
RUN_RETRY_STATUSES = (
    ScheduledPostRun.STATUS_PENDING,
    ScheduledPostRun.STATUS_BACKOFF,
    ScheduledPostRun.STATUS_PARTIAL_SUCCESS,
)
RUN_LOCK_TTL_MINUTES = 30
INSTAGRAM_CONTENT_LIMIT_DEFAULT = 100
PLATFORM_TERMINAL_LOG_STATUSES = {PostLog.STATUS_SUCCESS, PostLog.STATUS_SKIPPED}


def _scheduler_backlog_days() -> int:
    return max(int(getattr(settings, "SCHEDULER_BACKLOG_DAYS", 2)), 1)


def _scheduler_max_runs_per_tick() -> int:
    return max(int(getattr(settings, "SCHEDULER_MAX_RUNS_PER_TICK", 5)), 1)


def _scheduler_partial_retry_minutes() -> int:
    return max(int(getattr(settings, "SCHEDULER_PARTIAL_RETRY_MINUTES", 15)), 1)


def _scheduler_partial_max_attempts() -> int:
    return max(int(getattr(settings, "SCHEDULER_PARTIAL_MAX_ATTEMPTS", 3)), 1)


def _parse_graph_response(response) -> dict:
    try:
        data = response.json()
    except ValueError:
        snippet = (response.text or "").strip()
        if snippet:
            snippet = snippet[:300]
        else:
            snippet = "<empty response body>"
        raise PublishingError(
            f"Meta returned a non-JSON response (status {response.status_code}): {snippet}"
        )
    return data


def _is_meta_rate_limit_error(message: str) -> bool:
    text = (message or "").lower()
    return any(marker in text for marker in RATE_LIMIT_MARKERS)


def _is_instagram_publish_action_limit(message: str) -> bool:
    text = (message or "").lower()
    return "subcode=2207051" in text or "subcode: 2207051" in text or "error_subcode=2207051" in text


def _is_transient_backoff_error(message: str) -> bool:
    text = (message or "").lower()
    return any(marker in text for marker in TRANSIENT_BACKOFF_MARKERS)


def _is_fatal_auth_error(message: str) -> bool:
    text = (message or "").lower()
    return any(marker in text for marker in AUTH_FATAL_MARKERS)


def _is_instagram_file_failure(message: str) -> bool:
    text = message.partition(" | Diagnostics:")[0].lower()
    if (
        _is_meta_rate_limit_error(text)
        or _is_instagram_publish_action_limit(text)
        or _is_fatal_auth_error(text)
        or "authorization error" in text
        or "permission" in text
        or re.search(r"\bcode\s*[:=]\s*(?:4|10|17|32|190|200|613)\b", text)
    ):
        return False
    return "instagram container failed with status error" in text or bool(
        re.search(r"\b(?:error_)?subcode\s*[:=]\s*2207085\b", text)
    )


def _hold_repeated_instagram_failure(target, file_obj, scheduled_for, scheduled_run):
    if not file_obj.get("mimeType", "").startswith("video/"):
        return
    attempts = _scheduler_partial_max_attempts()
    logs = target.post_logs.filter(platform=SocialAccount.INSTAGRAM, drive_file_id=file_obj["id"])
    latest = list(
        logs.filter(status=PostLog.STATUS_FAILED).order_by("-created_at", "-pk")
        .values_list("message", flat=True)[:attempts]
    )
    if len(latest) < attempts or not all(_is_instagram_file_failure(message) for message in latest):
        return

    reason = f"Instagram video held for review after {attempts} consecutive file-level container failures."
    logs.get_or_create(
        target=target, platform=SocialAccount.INSTAGRAM, drive_file_id=file_obj["id"],
        status=PostLog.STATUS_SKIPPED,
        defaults={
            "scheduled_for": scheduled_for,
            "scheduled_run": scheduled_run,
            "drive_file_name": file_obj.get("name", ""),
            "message": reason,
        },
    )
    raise MediaHeld(reason)


def _is_content_exhausted_error(message: str) -> bool:
    text = (message or "").lower()
    return any(marker in text for marker in CONTENT_EXHAUSTED_MARKERS)


def _app_rate_limit_backoff_minutes() -> int:
    return getattr(
        settings,
        "META_APP_RATE_LIMIT_BACKOFF_MINUTES",
        settings.META_RATE_LIMIT_BACKOFF_MINUTES,
    )


def _backoff_minutes_for_failure(message: str) -> int:
    if _is_synthetic_backoff_message(message):
        return 0
    if _is_meta_rate_limit_error(message):
        return _app_rate_limit_backoff_minutes()
    if _is_transient_backoff_error(message):
        return settings.META_RATE_LIMIT_BACKOFF_MINUTES
    return 0


def _is_synthetic_backoff_message(message: str) -> bool:
    text = (message or "").lower()
    return text.startswith("meta rate limit backoff active") or text.startswith("meta transient backoff active")


def _format_graph_error(data: dict, fallback_text: str = "") -> str:
    error = data.get("error") if isinstance(data, dict) else None
    if not isinstance(error, dict):
        return fallback_text

    parts = [str(error.get("message") or fallback_text or "Meta Graph API error").strip()]
    detail_parts = []
    for label, key in (
        ("type", "type"),
        ("code", "code"),
        ("subcode", "error_subcode"),
        ("trace", "fbtrace_id"),
    ):
        value = error.get(key)
        if value not in (None, ""):
            detail_parts.append(f"{label}={value}")
    if detail_parts:
        parts.append(f"Meta error details: {', '.join(detail_parts)}")
    return " | ".join(part for part in parts if part)


def _backoff_message_for_failure(message: str, scope: str = "target/platform/file") -> str:
    if _is_meta_rate_limit_error(message):
        return (
            f"Meta rate limit backoff active for this {scope}. "
            f"Skipping publish retry for up to {_app_rate_limit_backoff_minutes()} minutes after the latest rate-limit response."
        )
    if _is_transient_backoff_error(message):
        return (
            f"Meta transient backoff active for this {scope}. "
            f"Skipping publish retry for up to {settings.META_RATE_LIMIT_BACKOFF_MINUTES} minutes after the latest transient Meta failure."
        )
    return ""


def _recent_backoff(target: PublishingTarget, platform: str, drive_file_id: str) -> tuple[str, object | None]:
    if not drive_file_id:
        return "", None
    now = timezone.now()
    since = now - timedelta(minutes=max(settings.META_RATE_LIMIT_BACKOFF_MINUTES, _app_rate_limit_backoff_minutes()))
    recent_messages = (
        target.post_logs.filter(
            platform=platform,
            drive_file_id=drive_file_id,
            status=PostLog.STATUS_FAILED,
            created_at__gte=since,
        )
        .exclude(Q(message="") | Q(message__startswith=FACEBOOK_RETRY_APPROVED))
        .order_by("-created_at")
        .values_list("message", "created_at")[:10]
    )
    for message, created_at in recent_messages:
        backoff_minutes = _backoff_minutes_for_failure(message)
        if not backoff_minutes or created_at < now - timedelta(minutes=backoff_minutes):
            continue
        backoff_message = _backoff_message_for_failure(message)
        if backoff_message:
            return backoff_message, created_at + timedelta(minutes=backoff_minutes)
    return "", None


def recent_backoff_message(target: PublishingTarget, platform: str, drive_file_id: str) -> str:
    message, _retry_at = _recent_backoff(target, platform, drive_file_id)
    return message


def _latest_real_success_after_credential_failure(target: PublishingTarget, platform: str, created_at) -> bool:
    return PostLog.objects.filter(
        target__credential=target.credential,
        platform=platform,
        status=PostLog.STATUS_SUCCESS,
        created_at__gt=created_at,
    ).exclude(meta_creation_id__startswith="manual-").exists()


def _recent_credential_backoff(target: PublishingTarget, platform: str) -> tuple[str, object | None]:
    if not target.credential_id:
        return "", None
    now = timezone.now()
    since = now - timedelta(minutes=_app_rate_limit_backoff_minutes())
    recent_messages = (
        PostLog.objects.filter(
            target__credential=target.credential,
            platform=platform,
            status=PostLog.STATUS_FAILED,
            created_at__gte=since,
        )
        .exclude(message="")
        .order_by("-created_at")
        .values_list("message", "created_at")[:20]
    )
    for message, created_at in recent_messages:
        if not _is_meta_rate_limit_error(message):
            continue
        if platform == SocialAccount.INSTAGRAM and _is_instagram_publish_action_limit(message):
            continue
        backoff_minutes = _backoff_minutes_for_failure(message)
        if not backoff_minutes or created_at < now - timedelta(minutes=backoff_minutes):
            continue
        if _latest_real_success_after_credential_failure(target, platform, created_at):
            continue
        return _backoff_message_for_failure(message, scope="credential/platform"), created_at + timedelta(minutes=backoff_minutes)
    return "", None


def recent_credential_backoff_message(target: PublishingTarget, platform: str) -> str:
    message, _retry_at = _recent_credential_backoff(target, platform)
    return message


def _request_with_retries(method: str, url: str, **kwargs):
    last_exc = None
    for attempt in range(settings.META_GRAPH_RETRY_COUNT + 1):
        try:
            return requests.request(method, url, timeout=settings.META_GRAPH_TIMEOUT_SECONDS, **kwargs)
        except (requests.Timeout, requests.ConnectionError) as exc:
            if method.lower() == "post":
                raise PublishUncertain("Meta did not confirm the write.") from exc
            last_exc = exc
            if attempt >= settings.META_GRAPH_RETRY_COUNT:
                break
            time.sleep(settings.META_GRAPH_RETRY_SLEEP_SECONDS)
    raise PublishingError(f"Meta request failed after retries: {last_exc}")


def _graph_post(path: str, access_token: str, payload: dict) -> dict:
    response = _request_with_retries(
        "post",
        f"{settings.META_GRAPH_BASE_URL}{path}",
        data={**payload, "access_token": access_token},
        allow_redirects=False,
    )
    data = _parse_write_response(response)
    if response.status_code >= 400 or data.get("error"):
        message = _format_graph_error(data, response.text)
        raise PublishingError(message)
    return data


def _parse_write_response(response):
    if response.status_code >= 500 or 300 <= response.status_code < 400:
        raise PublishUncertain(f"Meta returned HTTP {response.status_code} after a write.")
    try:
        return _parse_graph_response(response)
    except PublishingError as exc:
        if response.status_code < 400:
            raise PublishUncertain("Meta returned an unreadable write response.") from exc
        raise


def _graph_post_multipart(path: str, access_token: str, payload: dict,
                          file_field: str, file_data: tuple) -> dict:
    """Post to Meta Graph API with multipart file upload (binary source).

    Uses a longer timeout than URL-based calls because the full file body is
    being uploaded in the request.  Retries are skipped for binary uploads —
    re-sending a large file on transient errors wastes time and the first
    attempt already waited long enough.
    """
    upload_timeout = max(settings.META_GRAPH_TIMEOUT_SECONDS, 300)
    body = MultipartUpload({**payload, "access_token": access_token}, file_field, file_data)
    try:
        response = requests.post(
            f"{settings.META_GRAPH_BASE_URL}{path}",
            data=body,
            headers={"Content-Type": body.content_type},
            timeout=upload_timeout,
            allow_redirects=False,
        )
    except (requests.Timeout, requests.ConnectionError, OSError) as exc:
        raise PublishUncertain("Meta did not confirm the binary upload.") from exc
    data = _parse_write_response(response)
    if response.status_code >= 400 or data.get("error"):
        message = _format_graph_error(data, response.text)
        raise PublishingError(message)
    return data


def _graph_get(path: str, access_token: str, params: dict | None = None) -> dict:
    query = {"access_token": access_token}
    if params:
        query.update(params)
    response = _request_with_retries(
        "get",
        f"{settings.META_GRAPH_BASE_URL}{path}",
        params=query,
    )
    data = _parse_graph_response(response)
    if response.status_code >= 400 or data.get("error"):
        message = _format_graph_error(data, response.text)
        raise PublishingError(message)
    return data


def get_daily_slots(target: PublishingTarget, day=None) -> list[datetime]:
    now = timezone.localtime(day or timezone.now())
    explicit_times = target.posting_times or []
    if len(explicit_times) == target.posts_per_day:
        slots = []
        for value in explicit_times:
            slot_time = datetime.strptime(value, "%H:%M").time()
            slots.append(timezone.make_aware(datetime.combine(now.date(), slot_time)))
        return sorted(slots)
    start_dt = timezone.make_aware(datetime.combine(now.date(), target.posting_window_start))
    end_dt = timezone.make_aware(datetime.combine(now.date(), target.posting_window_end))
    if target.posts_per_day == 1:
        return [start_dt]
    interval = (end_dt - start_dt) / (target.posts_per_day - 1)
    return [start_dt + interval * index for index in range(target.posts_per_day)]


def _backlog_start(now) -> datetime:
    local_now = timezone.localtime(now)
    start_date = local_now.date() - timedelta(days=_scheduler_backlog_days() - 1)
    return timezone.make_aware(datetime.combine(start_date, datetime.min.time()))


def _eligible_slots(target: PublishingTarget, now) -> list[datetime]:
    local_now = timezone.localtime(now)
    return sorted(slot for slot in get_daily_slots(target, local_now) if slot <= local_now)


def ensure_scheduled_runs(target: PublishingTarget, now) -> list[ScheduledPostRun]:
    runs: list[ScheduledPostRun] = []
    active_platforms = set(_active_platforms(target))
    for slot in _eligible_slots(target, now):
        try:
            run, _ = ScheduledPostRun.objects.get_or_create(target=target, scheduled_for=slot)
        except IntegrityError:
            run = ScheduledPostRun.objects.get(target=target, scheduled_for=slot)
        if run.status == ScheduledPostRun.STATUS_CANCELED and not run.is_control_scheduled:
            ScheduledPostRun.objects.filter(pk=run.pk, status=ScheduledPostRun.STATUS_CANCELED).update(
                status=ScheduledPostRun.STATUS_PENDING, next_retry_at=None, last_error=""
            )
            run.refresh_from_db()
        if run.status not in ScheduledPostRun.TERMINAL_STATUSES:
            _sync_run_successes(run, active_platforms)
            if run.status == ScheduledPostRun.STATUS_SUCCESS:
                run.save(update_fields=["drive_file_id", "drive_file_name", "status", "platform_status", "next_retry_at", "last_error", "updated_at"])
        runs.append(run)
    return runs


def cancel_removed_slots(target: PublishingTarget, now=None):
    now = timezone.localtime(now or timezone.now())
    runs = target.scheduled_runs.filter(is_manual=False, status__in=RUN_RETRY_STATUSES)
    for run in runs.only("scheduled_for"):
        if run.scheduled_for not in get_daily_slots(target, run.scheduled_for):
            runs.filter(pk=run.pk).update(
                status=ScheduledPostRun.STATUS_CANCELED,
                next_retry_at=None,
                last_error="Removed from the posting schedule.",
                updated_at=now,
            )


def _run_due_queryset(target: PublishingTarget, now):
    stale_lock_before = now - timedelta(minutes=RUN_LOCK_TTL_MINUTES)
    return (
        target.scheduled_runs.filter(scheduled_for__lte=now, scheduled_for__gte=_backlog_start(now))
        .filter(
            Q(status__in=RUN_RETRY_STATUSES)
            | Q(status=ScheduledPostRun.STATUS_RUNNING, locked_at__lt=stale_lock_before)
        )
        .filter(Q(next_retry_at__isnull=True) | Q(next_retry_at__lte=now))
        .order_by("scheduled_for")
    )


def _claim_run(run: ScheduledPostRun, now) -> ScheduledPostRun | None:
    stale_lock_before = now - timedelta(minutes=RUN_LOCK_TTL_MINUTES)
    owner = f"{os.getpid()}:{uuid.uuid4().hex[:12]}"
    with transaction.atomic():
        updated = (
            ScheduledPostRun.objects.filter(pk=run.pk)
            .filter(
                Q(status__in=RUN_RETRY_STATUSES)
                | Q(status=ScheduledPostRun.STATUS_RUNNING, locked_at__lt=stale_lock_before)
            )
            .filter(Q(next_retry_at__isnull=True) | Q(next_retry_at__lte=now))
            .update(status=ScheduledPostRun.STATUS_RUNNING, lock_owner=owner, locked_at=now)
        )
    if not updated:
        return None
    return ScheduledPostRun.objects.select_related("target", "target__credential", "target__facebook_account", "target__instagram_account").get(pk=run.pk)


def _sync_run_successes(run: ScheduledPostRun, active_platforms: set[str]) -> None:
    statuses = dict(run.platform_status or {})
    first_log = (
        run.target.post_logs.filter(scheduled_for=run.scheduled_for)
        .exclude(drive_file_id="")
        .order_by("created_at")
        .first()
    )
    if first_log and not run.drive_file_id:
        run.drive_file_id = first_log.drive_file_id
        run.drive_file_name = first_log.drive_file_name
    for platform in active_platforms:
        terminal_status = ""
        slot_status = (
            run.target.post_logs.filter(
                scheduled_for=run.scheduled_for,
                platform=platform,
                status__in=PLATFORM_TERMINAL_LOG_STATUSES,
            )
            .order_by("-created_at")
            .values_list("status", flat=True)
            .first()
        )
        if slot_status:
            terminal_status = slot_status
        elif run.drive_file_id:
            terminal_status = _platform_terminal_for_file(run.target, platform, run.drive_file_id)
        if terminal_status:
            statuses[platform] = terminal_status
    if active_platforms and all(statuses.get(platform) in PLATFORM_TERMINAL_LOG_STATUSES for platform in active_platforms):
        if all(statuses.get(platform) == PostLog.STATUS_SUCCESS for platform in active_platforms):
            run.status = ScheduledPostRun.STATUS_SUCCESS
        else:
            run.status = ScheduledPostRun.STATUS_SKIPPED
        run.next_retry_at = None
        run.last_error = ""
    run.platform_status = statuses

def _locked_file_from_run(run: ScheduledPostRun) -> dict:
    if not run.drive_file_id:
        file_obj = _get_slot_locked_file(run.target, run.scheduled_for)
        run.drive_file_id = file_obj.get("id", "")
        run.drive_file_name = file_obj.get("name", "")
        run.drive_mime_type = file_obj.get("mimeType", "")
        run.save(update_fields=["drive_file_id", "drive_file_name", "drive_mime_type", "updated_at"])
        return file_obj

    files = list_folder_files(run.target.drive_folder_id)
    for file_obj in files:
        if file_obj.get("id") == run.drive_file_id and is_publishable_media(file_obj):
            return file_obj
    raise PublishingError("The media file already assigned to this scheduled run is no longer available in Drive.")


def pick_next_file(target: PublishingTarget) -> dict:
    validate_target_drive_folder(target)
    files = list_folder_files(target.drive_folder_id)
    media_files = [file_obj for file_obj in files if is_publishable_media(file_obj)]
    used_ids = list(
        target.post_logs.filter(status=PostLog.STATUS_SUCCESS)
        .exclude(drive_file_id="")
        .values_list("drive_file_id", flat=True)
    )
    for file_obj in media_files:
        if file_obj["id"] not in used_ids:
            return file_obj
    if media_files:
        raise PublishingError("All unique media files in the configured Google Drive folder have already been published. Add new files to continue posting.")
    raise PublishingError("No publishable image or video files found in the configured Google Drive folder.")


def _active_platforms(target: PublishingTarget) -> list[str]:
    platforms = []
    if target.facebook_account:
        platforms.append(SocialAccount.FACEBOOK)
    if target.instagram_account:
        platforms.append(SocialAccount.INSTAGRAM)
    return platforms


def _target_has_publish_config(target: PublishingTarget) -> bool:
    return bool(target.drive_folder_id and _active_platforms(target))


def _get_slot_locked_file(target: PublishingTarget, scheduled_for) -> dict:
    locked_file_id = (
        target.post_logs.filter(scheduled_for=scheduled_for)
        .exclude(drive_file_id="")
        .order_by("created_at")
        .values_list("drive_file_id", flat=True)
        .first()
    )
    if not locked_file_id:
        return pick_next_shared_file(target)

    files = list_folder_files(target.drive_folder_id)
    for file_obj in files:
        if file_obj.get("id") == locked_file_id and is_publishable_media(file_obj):
            return file_obj
    raise PublishingError("The media file already assigned to this slot is no longer available in Drive.")


def pick_next_shared_file(target: PublishingTarget) -> dict:
    validate_target_drive_folder(target)
    files = list_folder_files(target.drive_folder_id)
    media_files = [file_obj for file_obj in files if is_publishable_media(file_obj)]
    active_platforms = set(_active_platforms(target))
    terminal_rows = list(
        target.post_logs.filter(status__in=PLATFORM_TERMINAL_LOG_STATUSES)
        .exclude(drive_file_id="")
        .values("drive_file_id", "platform")
    )
    terminal_map = {}
    for row in terminal_rows:
        terminal_map.setdefault(row["drive_file_id"], set()).add(row["platform"])
    unconfirmed_facebook = set(target.post_logs.filter(
        platform=SocialAccount.FACEBOOK, message__startswith=FACEBOOK_UNCERTAIN
    ).values_list("drive_file_id", flat=True))
    reserved_video_ids = set(target.scheduled_runs.filter(
        is_control_scheduled=True, scheduled_for__gte=_backlog_start(timezone.now()),
    ).exclude(status__in=ScheduledPostRun.TERMINAL_STATUSES).values_list("drive_file_id", flat=True))

    for file_obj in media_files:
        if (
            file_obj["id"] not in unconfirmed_facebook
            and file_obj["id"] not in reserved_video_ids
            and terminal_map.get(file_obj["id"], set()) != active_platforms
        ):
            return file_obj
    if any(file_obj["id"] in unconfirmed_facebook and terminal_map.get(file_obj["id"], set()) != active_platforms for file_obj in media_files):
        raise PublishingError("No new media available. An unconfirmed Facebook post needs a live-page check.")
    if any(file_obj["id"] in reserved_video_ids for file_obj in media_files):
        raise PublishingError("No publishable image or video files available for this slot. Remaining videos are reserved for one-time posts.")
    if media_files:
        raise PublishingError("All unique media files in the configured Google Drive folder have already been published on every active platform. Add new files to continue posting.")
    raise PublishingError("No publishable image or video files found in the configured Google Drive folder.")


def _platform_already_succeeded_for_file(target: PublishingTarget, platform: str, drive_file_id: str) -> bool:
    return target.post_logs.filter(
        platform=platform,
        drive_file_id=drive_file_id,
        status=PostLog.STATUS_SUCCESS,
    ).exists()


def _platform_terminal_for_file(target: PublishingTarget, platform: str, drive_file_id: str) -> str:
    return (
        target.post_logs.filter(
            platform=platform,
            drive_file_id=drive_file_id,
            status__in=PLATFORM_TERMINAL_LOG_STATUSES,
        )
        .order_by("-created_at")
        .values_list("status", flat=True)
        .first()
        or ""
    )


def _platform_publish_lock_key(target: PublishingTarget, platform: str) -> str:
    return f"publish-platform:{target.id}:{platform}"


def _slot_is_complete(target: PublishingTarget, scheduled_for, active_platforms: set[str]) -> bool:
    if not active_platforms:
        return False
    run = target.scheduled_runs.filter(scheduled_for=scheduled_for).first()
    if run and run.status == ScheduledPostRun.STATUS_SUCCESS:
        return True
    slot_successes = set(
        target.post_logs.filter(
            scheduled_for=scheduled_for,
            status=PostLog.STATUS_SUCCESS,
        ).values_list("platform", flat=True)
    )
    return slot_successes == active_platforms


def build_caption(target: PublishingTarget, file_obj: dict | None = None) -> str:
    if file_obj and target.ai_enabled and target.ai_auto_caption_enabled:
        try:
            ai_caption = build_ai_caption_for_media(target, file_obj)
            if ai_caption:
                return ai_caption.replace("\r\n", "\n").replace("\r", "\n")
        except AIServiceError:
            pass

    if target.default_caption.strip():
        return target.default_caption.strip().replace("\r\n", "\n").replace("\r", "\n")

    files = list_folder_files(target.drive_folder_id)
    caption_file = find_caption_file(files)
    if not caption_file:
        return ""

    caption_bytes = download_drive_file(caption_file["id"])
    return caption_bytes.decode("utf-8-sig", errors="replace").strip().replace("\r\n", "\n").replace("\r", "\n")


def _facebook_image_needs_resize(file_obj: dict) -> bool:
    try:
        return int(file_obj.get("size") or 0) > FACEBOOK_PHOTO_MAX_BYTES
    except (TypeError, ValueError):
        return False


def _publish_to_facebook(target: PublishingTarget, file_obj: dict) -> str:
    if not target.facebook_account:
        return ""
    token = target.facebook_account.access_token
    if not token:
        raise PublishingError("Facebook Page access token not available.")
    caption = build_caption(target, file_obj=file_obj)
    mime_type = file_obj.get("mimeType", "")

    # Pre-cache the asset once (avoids duplicate Drive downloads in fallback path).
    # Images over Meta's 10 MB Page Photos limit are re-encoded/downscaled into a
    # Facebook-ready JPEG; normal-sized images keep their original bytes.
    fb_variant = "default"
    if mime_type.startswith("image/") and _facebook_image_needs_resize(file_obj):
        fb_variant = "facebook_image"
    asset = None
    try:
        asset = ensure_cached_asset(target, file_obj, variant=fb_variant)
    except Exception:
        pass

    errors: list[str] = []

    # Strategy 1: Direct binary upload — matches how official apps publish
    # and typically receives better algorithmic distribution from Meta.
    if asset and asset.local_path and Path(asset.local_path).exists():
        try:
            filename = asset.public_filename or file_obj.get("name", "media")
            content_type = asset.content_type or mime_type or "application/octet-stream"
            with Path(asset.local_path).open("rb") as file_handle:
                if mime_type.startswith("video/"):
                    result = _graph_post_multipart(
                        f"/{target.facebook_account.external_id}/videos",
                        token,
                        {
                            "description": caption,
                            "published": "true",
                        },
                        "source",
                        (filename, file_handle, content_type),
                    )
                else:
                    result = _graph_post_multipart(
                        f"/{target.facebook_account.external_id}/photos",
                        token,
                        {
                            "caption": caption,
                            "published": "true",
                        },
                        "source",
                        (filename, file_handle, content_type),
                    )
            return _facebook_post_id(result)
        except PublishUncertain:
            raise
        except PublishingError as exc:
            errors.append(f"binary upload -> {exc}")

    # Strategy 2: URL-based upload (fallback)
    media_urls = []
    if asset and is_public_base_ready():
        media_urls = [build_public_asset_url(asset)]
    if not media_urls and settings.ALLOW_LEGACY_PUBLIC_MEDIA_FALLBACK:
        media_urls = build_proxy_urls(target.id, file_obj["id"], file_obj.get("name", "media")) if is_public_base_ready() else []
    if not media_urls and settings.ALLOW_LEGACY_PUBLIC_MEDIA_FALLBACK:
        media_urls = get_public_media_urls(file_obj)
    for media_url in media_urls:
        try:
            if mime_type.startswith("video/"):
                result = _graph_post(
                    f"/{target.facebook_account.external_id}/videos",
                    token,
                    {
                        "file_url": media_url,
                        "description": caption,
                        "published": "true",
                    },
                )
            else:
                result = _graph_post(
                    f"/{target.facebook_account.external_id}/photos",
                    token,
                    {
                        "url": media_url,
                        "caption": caption,
                        "published": "true",
                    },
                )
            return _facebook_post_id(result)
        except PublishUncertain:
            raise
        except PublishingError as exc:
            errors.append(f"{media_url} -> {exc}")
    raise PublishingError("Facebook publish failed: " + " | ".join(errors))


def _facebook_post_id(result):
    post_id = result.get("post_id") or result.get("id")
    if not post_id:
        raise PublishUncertain("Meta returned no Facebook post ID.")
    return post_id


def _check_instagram_content_publishing_limit(instagram_account_id: str, access_token: str) -> None:
    data = _graph_get(f"/{instagram_account_id}/content_publishing_limit", access_token)
    rows = data.get("data") if isinstance(data, dict) else None
    if isinstance(rows, list) and rows:
        row = rows[0] if isinstance(rows[0], dict) else {}
    elif isinstance(data, dict):
        row = data
    else:
        row = {}

    raw_usage = row.get("quota_usage") or row.get("usage") or row.get("used")
    config = row.get("config") if isinstance(row.get("config"), dict) else {}
    raw_total = config.get("quota_total") or row.get("quota_total") or row.get("limit") or INSTAGRAM_CONTENT_LIMIT_DEFAULT
    try:
        usage = int(raw_usage)
        total = int(raw_total)
    except (TypeError, ValueError):
        return
    if total > 0 and usage >= total:
        raise PublishBackoff(
            f"Instagram content publishing limit reached for this account ({usage}/{total} API posts in the rolling window)."
        )


def _publish_to_instagram(target: PublishingTarget, file_obj: dict) -> str:
    if not target.instagram_account:
        return ""
    page_token = target.facebook_account.access_token if target.facebook_account else ""
    token = target.instagram_account.access_token or page_token or target.credential.access_token
    if not token:
        raise PublishingError("Instagram publishing token not available.")
    _check_instagram_content_publishing_limit(target.instagram_account.external_id, token)
    caption = build_caption(target, file_obj=file_obj)
    errors = []
    mime_type = file_obj.get("mimeType", "")
    variant = "instagram_image" if mime_type.startswith("image/") else ""
    media_urls = get_cached_public_urls(target, file_obj, variant=variant or "default")
    if not media_urls and settings.ALLOW_LEGACY_PUBLIC_MEDIA_FALLBACK:
        media_urls = build_proxy_urls(target.id, file_obj["id"], file_obj.get("name", "media"), variant=variant) if is_public_base_ready() else []
    if not media_urls and settings.ALLOW_LEGACY_PUBLIC_MEDIA_FALLBACK:
        media_urls = get_public_media_urls(file_obj)
    for media_url in media_urls:
        try:
            payload = {"caption": caption}
            if mime_type.startswith("video/"):
                payload.update(
                    {
                        "media_type": "REELS",
                        "video_url": media_url,
                        "share_to_feed": "true",
                    }
                )
            else:
                payload["image_url"] = media_url

            prior_container_id = _latest_uncertain_instagram_container_id(target, file_obj["id"])
            if prior_container_id:
                publish = _publish_instagram_container_with_retry(
                    target.instagram_account.external_id,
                    prior_container_id,
                    token,
                    wait_error=PublishingError("Retrying existing uncertain Instagram container."),
                )
                return publish.get("id") or prior_container_id

            creation = _graph_post(f"/{target.instagram_account.external_id}/media", token, payload)
            container_id = creation.get("id", "")
            try:
                _wait_for_instagram_container(container_id, token)
            except PublishingError as exc:
                if not _is_instagram_status_poll_auth_error(exc):
                    raise InstagramContainerError(str(exc), container_id=container_id)
                try:
                    publish = _publish_instagram_container_with_retry(
                        target.instagram_account.external_id,
                        container_id,
                        token,
                        wait_error=exc,
                    )
                    return publish.get("id") or container_id
                except PublishingError as publish_exc:
                    raise InstagramContainerError(str(publish_exc), container_id=container_id)
            try:
                publish = _publish_instagram_container(target.instagram_account.external_id, container_id, token)
                return publish.get("id") or container_id
            except PublishingError as exc:
                if _is_instagram_publish_action_limit(str(exc)):
                    if _instagram_container_is_published(container_id, token):
                        return container_id
                raise InstagramContainerError(str(exc), container_id=container_id)
        except InstagramContainerError as exc:
            errors.append(f"{media_url} -> {exc}")
            raise
        except PublishingError as exc:
            errors.append(f"{media_url} -> {exc}")
    raise PublishingError("Instagram publish failed for all tested public URLs: " + " | ".join(errors))


def _latest_uncertain_instagram_container_id(target: PublishingTarget, drive_file_id: str) -> str:
    if not drive_file_id:
        return ""
    since = timezone.now() - timedelta(hours=24)
    row = (
        target.post_logs.filter(
            platform=SocialAccount.INSTAGRAM,
            drive_file_id=drive_file_id,
            status=PostLog.STATUS_FAILED,
            created_at__gte=since,
        )
        .exclude(meta_creation_id="")
        .order_by("-created_at")
        .values("meta_creation_id", "message")
        .first()
    )
    if not row:
        return ""
    message = (row.get("message") or "").lower()
    if "after container creation" in message or "container publish state is uncertain" in message:
        return row.get("meta_creation_id") or ""
    return ""


def _publish_instagram_container(instagram_account_id: str, container_id: str, access_token: str) -> dict:
    return _graph_post(
        f"/{instagram_account_id}/media_publish",
        access_token,
        {"creation_id": container_id},
    )


def _instagram_container_is_published(container_id: str, access_token: str) -> bool:
    if not container_id:
        return False
    try:
        container = _graph_get(f"/{container_id}", access_token, {"fields": "status_code,status"})
    except PublishingError:
        return False
    status_code = (container.get("status_code") or container.get("status") or "").upper()
    return status_code == "PUBLISHED"


def _is_instagram_status_poll_auth_error(exc: PublishingError) -> bool:
    message = str(exc).lower()
    return "authorization" in message or "permission" in message or "oauth" in message


def _is_instagram_container_not_ready_error(exc: PublishingError) -> bool:
    message = str(exc).lower()
    return any(
        marker in message
        for marker in (
            "not available",
            "not ready",
            "not finished",
            "processing",
            "not been processed",
            "media id",
        )
    )


def _publish_instagram_container_with_retry(
    instagram_account_id: str,
    container_id: str,
    access_token: str,
    *,
    wait_error: PublishingError,
) -> dict:
    last_publish_error: PublishingError | None = None
    for attempt in range(settings.INSTAGRAM_CONTAINER_MAX_POLLS):
        if attempt:
            time.sleep(settings.INSTAGRAM_CONTAINER_POLL_SECONDS)
        try:
            return _publish_instagram_container(instagram_account_id, container_id, access_token)
        except PublishingError as exc:
            last_publish_error = exc
            if not _is_instagram_container_not_ready_error(exc):
                break
    if last_publish_error:
        raise PublishingError(
            "Instagram status polling failed after container creation, and direct publish fallback also failed. "
            f"Status poll error: {wait_error}. Publish error: {last_publish_error}"
        )
    raise wait_error


def _wait_for_instagram_container(container_id: str, access_token: str) -> None:
    if not container_id:
        raise PublishingError("Instagram container ID missing.")

    for attempt in range(settings.INSTAGRAM_CONTAINER_MAX_POLLS):
        container = _graph_get(f"/{container_id}", access_token, {"fields": "status_code,status"})
        status_code = (container.get("status_code") or container.get("status") or "").upper()
        if status_code in {"FINISHED", "PUBLISHED"}:
            return
        if status_code in {"ERROR", "EXPIRED"}:
            raise PublishingError(f"Instagram container failed with status {status_code}.")
        if attempt < settings.INSTAGRAM_CONTAINER_MAX_POLLS - 1:
            time.sleep(settings.INSTAGRAM_CONTAINER_POLL_SECONDS)

    raise PublishingError("Instagram container processing timed out before reaching FINISHED.")


def publish_platform(
    target: PublishingTarget,
    platform: str,
    scheduled_for=None,
    file_obj: dict | None = None,
    scheduled_run: ScheduledPostRun | None = None,
) -> None:
    scheduled_for = scheduled_for or timezone.now()
    file_obj = file_obj or _get_slot_locked_file(target, scheduled_for)
    if _platform_already_succeeded_for_file(target, platform, file_obj["id"]):
        return
    lock_key = _platform_publish_lock_key(target, platform)
    with process_lock(lock_key) as acquired:
        if not acquired:
            raise PublishBackoff(
                "Another publish run is already active for this target and platform.",
                retry_at=timezone.now() + timedelta(minutes=_scheduler_partial_retry_minutes()),
            )
        if _platform_already_succeeded_for_file(target, platform, file_obj["id"]):
            return
        _publish_platform_with_lock(target, platform, scheduled_for, file_obj, scheduled_run)


def _publish_platform_with_lock(
    target: PublishingTarget,
    platform: str,
    scheduled_for,
    file_obj: dict,
    scheduled_run: ScheduledPostRun | None = None,
) -> None:
    if platform == SocialAccount.INSTAGRAM:
        _hold_repeated_instagram_failure(target, file_obj, scheduled_for, scheduled_run)
    if platform == SocialAccount.FACEBOOK and target.post_logs.filter(
        platform=platform, drive_file_id=file_obj["id"], message__startswith=FACEBOOK_UNCERTAIN
    ).exists():
        raise PublishingError(f"{FACEBOOK_UNCERTAIN}. Verify the live page before retrying this file.")
    backoff_message, retry_at = _recent_backoff(target, platform, file_obj["id"])
    if not backoff_message:
        backoff_message, retry_at = _recent_credential_backoff(target, platform)
    if backoff_message:
        raise PublishBackoff(backoff_message, retry_at=retry_at)
    caption = build_caption(target, file_obj=file_obj)
    compliance = evaluate_publish_readiness(target, platform, file_obj, caption)
    if compliance.is_blocked:
        raise PublishingError(" | ".join(compliance.blocking_issues))

    log = PostLog.objects.create(
        target=target,
        scheduled_run=scheduled_run,
        platform=platform,
        scheduled_for=scheduled_for,
        drive_file_id=file_obj["id"],
        drive_file_name=file_obj["name"],
        message=FACEBOOK_UNCERTAIN if platform == SocialAccount.FACEBOOK else "",
    )
    try:
        creation_id = _publish_to_facebook(target, file_obj) if platform == SocialAccount.FACEBOOK else _publish_to_instagram(target, file_obj)
        log.status = PostLog.STATUS_SUCCESS
        log.published_at = timezone.now()
        log.meta_creation_id = creation_id
        warning_suffix = f" Warnings: {' ; '.join(compliance.warnings)}" if compliance.warnings else ""
        log.message = f"{platform.title()} post published.{warning_suffix}"
        log.save()
    except Exception as exc:
        log.status = PostLog.STATUS_FAILED
        if isinstance(exc, InstagramContainerError) and exc.container_id:
            log.meta_creation_id = exc.container_id
        warning_suffix = f" | Preflight warnings: {' ; '.join(compliance.warnings)}" if compliance.warnings else ""
        uncertain_suffix = ""
        if isinstance(exc, InstagramContainerError) and exc.container_id:
            uncertain_suffix = (
                " | Instagram container publish state is uncertain; the next retry will reuse "
                f"container {exc.container_id} instead of creating a duplicate container."
            )
        log.message = build_rejection_diagnostics(platform, file_obj, str(exc)) + uncertain_suffix + warning_suffix
        if platform == SocialAccount.FACEBOOK and isinstance(exc, PublishUncertain):
            log.message = f"{FACEBOOK_UNCERTAIN}. Verify the live page before retrying. {log.message}"
        log.save()
        if platform == SocialAccount.INSTAGRAM and _is_instagram_file_failure(str(exc)):
            _hold_repeated_instagram_failure(target, file_obj, scheduled_for, scheduled_run)
        raise

def publish_target(target: PublishingTarget, scheduled_for=None, scheduled_run: ScheduledPostRun | None = None) -> None:
    scheduled_for = scheduled_for or timezone.now()
    failures = []
    backoffs = []
    attempted = 0
    file_obj = _get_slot_locked_file(target, scheduled_for)
    for platform in _active_platforms(target):
        if _platform_already_succeeded_for_file(target, platform, file_obj["id"]):
            continue
        try:
            publish_platform(target, platform, scheduled_for=scheduled_for, file_obj=file_obj, scheduled_run=scheduled_run)
            attempted += 1
        except PublishBackoff as exc:
            backoffs.append(f"{platform}: {exc}")
        except Exception as exc:
            failures.append(f"{platform}: {exc}")

    if failures:
        target.last_status = "failed"
        target.last_error = " | ".join(failures)
        target.save(update_fields=["last_status", "last_error", "updated_at"])
        raise PublishingError(target.last_error)

    if backoffs:
        target.last_status = "backoff"
        target.last_error = " | ".join(backoffs)
        target.save(update_fields=["last_status", "last_error", "updated_at"])
        raise PublishBackoff(target.last_error)

    if attempted == 0:
        return

    target.last_posted_at = timezone.now()
    target.last_status = "success"
    target.last_error = ""
    target.save(update_fields=["last_posted_at", "last_status", "last_error", "updated_at"])


def queue_manual_publish(target: PublishingTarget) -> ScheduledPostRun:
    if not target.is_active:
        raise PublishingError("Target is inactive.")
    if not target.credential.is_active:
        raise PublishingError("Meta credential is archived.")
    if not target.drive_folder_id:
        raise PublishingError("Drive folder is not configured for this target.")
    if not _active_platforms(target):
        raise PublishingError("Link a Facebook Page or Instagram account before publishing.")
    with process_lock(f"manual-queue:{target.pk}") as acquired:
        if not acquired or target.scheduled_runs.filter(
            is_manual=True,
            is_control_scheduled=False,
            status__in=(*RUN_RETRY_STATUSES, ScheduledPostRun.STATUS_RUNNING),
            scheduled_for__gte=_backlog_start(timezone.now()),
        ).exists():
            raise PublishBackoff("A manual publish is already queued for this profile.")
        return target.scheduled_runs.create(is_manual=True, scheduled_for=timezone.now())


def publish_target_now(target: PublishingTarget) -> None:
    run = queue_manual_publish(target)
    claimed = _claim_run(run, run.scheduled_for)
    if not claimed:
        raise PublishBackoff("Another publish run is already active for this target/slot.")
    outcome = process_scheduled_run(claimed, run.scheduled_for)
    if outcome in {"backoff", "failed", "misconfigured", "content_exhausted"}:
        raise PublishingError(claimed.last_error or target.last_error or "Manual publish did not complete.")


def process_scheduled_run(run: ScheduledPostRun, now=None) -> str:
    now = timezone.localtime(now or timezone.now())
    target = run.target
    active_platforms = set(_active_platforms(target))

    run.attempt_count += 1
    run.next_retry_at = None
    run.last_error = ""
    _sync_run_successes(run, active_platforms)
    if run.status in {ScheduledPostRun.STATUS_SUCCESS, ScheduledPostRun.STATUS_SKIPPED}:
        run.lock_owner = ""
        run.locked_at = None
        run.save(update_fields=["attempt_count", "drive_file_id", "drive_file_name", "status", "platform_status", "next_retry_at", "last_error", "lock_owner", "locked_at", "updated_at"])
        return "complete"

    if not target.drive_folder_id:
        message = "Drive folder is not configured for this target."
        run.status = ScheduledPostRun.STATUS_MISCONFIGURED
        run.last_error = message
        run.lock_owner = ""
        run.locked_at = None
        run.save(update_fields=["attempt_count", "status", "last_error", "lock_owner", "locked_at", "updated_at"])
        target.last_status = "misconfigured"
        target.last_error = message
        target.save(update_fields=["last_status", "last_error", "updated_at"])
        return "misconfigured"

    if not active_platforms:
        message = "No Facebook or Instagram account linked for this target."
        run.status = ScheduledPostRun.STATUS_MISCONFIGURED
        run.last_error = message
        run.lock_owner = ""
        run.locked_at = None
        run.save(update_fields=["attempt_count", "status", "last_error", "lock_owner", "locked_at", "updated_at"])
        target.last_status = "misconfigured"
        target.last_error = message
        target.save(update_fields=["last_status", "last_error", "updated_at"])
        return "misconfigured"

    try:
        validate_target_drive_folder(target)
        file_obj = _locked_file_from_run(run)
    except (PublishingError, DriveConfigError) as exc:
        message = str(exc)
        run.status = ScheduledPostRun.STATUS_SKIPPED if _is_content_exhausted_error(message) else ScheduledPostRun.STATUS_FAILED
        run.last_error = message
        run.lock_owner = ""
        run.locked_at = None
        run.save(update_fields=["attempt_count", "status", "last_error", "lock_owner", "locked_at", "updated_at"])
        target.last_status = "content_exhausted" if _is_content_exhausted_error(message) else "failed"
        target.last_error = message
        target.save(update_fields=["last_status", "last_error", "updated_at"])
        return "content_exhausted" if _is_content_exhausted_error(message) else "failed"

    statuses = dict(run.platform_status or {})
    failures: list[str] = []
    backoffs: list[str] = []
    retry_times = []
    published_any = False
    held_messages = []

    for platform in active_platforms:
        if statuses.get(platform) == PostLog.STATUS_SKIPPED:
            continue
        if _platform_already_succeeded_for_file(target, platform, file_obj["id"]):
            statuses[platform] = PostLog.STATUS_SUCCESS
            continue
        try:
            publish_platform(target, platform, scheduled_for=run.scheduled_for, file_obj=file_obj, scheduled_run=run)
            statuses[platform] = PostLog.STATUS_SUCCESS
            published_any = True
        except MediaHeld as exc:
            statuses[platform] = PostLog.STATUS_SKIPPED
            held_messages.append(str(exc))
        except PublishBackoff as exc:
            statuses[platform] = ScheduledPostRun.STATUS_BACKOFF
            backoffs.append(f"{platform}: {exc}")
            if exc.retry_at:
                retry_times.append(exc.retry_at)
        except Exception as exc:
            statuses[platform] = PostLog.STATUS_FAILED
            failures.append(f"{platform}: {exc}")

    all_success = all(statuses.get(platform) == PostLog.STATUS_SUCCESS for platform in active_platforms)
    messages = failures + backoffs
    retry_minutes = max((_backoff_minutes_for_failure(message) for message in messages), default=0)

    if all(statuses.get(platform) in PLATFORM_TERMINAL_LOG_STATUSES for platform in active_platforms) and not all_success:
        run.status = ScheduledPostRun.STATUS_SKIPPED
        if held_messages:
            run.last_error = " | ".join(held_messages)
            target.last_status = "skipped"
            target.last_error = run.last_error
            target.save(update_fields=["last_status", "last_error", "updated_at"])
        outcome = "skipped"
    elif all_success:
        run.status = ScheduledPostRun.STATUS_SUCCESS
        run.next_retry_at = None
        run.last_error = ""
        target.last_posted_at = timezone.now()
        target.last_status = "success"
        target.last_error = ""
        target.save(update_fields=["last_posted_at", "last_status", "last_error", "updated_at"])
        outcome = "success" if published_any else "complete"
    elif backoffs or retry_minutes:
        run.status = ScheduledPostRun.STATUS_BACKOFF
        if retry_times:
            run.next_retry_at = max(retry_times)
        elif retry_minutes:
            run.next_retry_at = now + timedelta(minutes=retry_minutes)
        else:
            run.next_retry_at = now + timedelta(minutes=_scheduler_partial_retry_minutes())
        run.last_error = " | ".join(messages)
        target.last_status = "backoff"
        target.last_error = run.last_error
        target.save(update_fields=["last_status", "last_error", "updated_at"])
        outcome = "backoff"
    elif failures:
        has_partial_success = any(status == PostLog.STATUS_SUCCESS for status in statuses.values())
        has_fatal_auth_failure = any(_is_fatal_auth_error(message) for message in failures)
        if has_partial_success and not has_fatal_auth_failure and run.attempt_count < _scheduler_partial_max_attempts():
            run.status = ScheduledPostRun.STATUS_PARTIAL_SUCCESS
            run.next_retry_at = now + timedelta(minutes=_scheduler_partial_retry_minutes())
        else:
            run.status = ScheduledPostRun.STATUS_FAILED
            run.next_retry_at = None
        run.last_error = " | ".join(failures)
        target.last_status = "failed"
        target.last_error = run.last_error
        target.save(update_fields=["last_status", "last_error", "updated_at"])
        outcome = "failed"
    else:
        run.status = ScheduledPostRun.STATUS_SKIPPED
        run.next_retry_at = None
        run.last_error = "No platforms needed publishing for this scheduled run."
        outcome = "skipped"

    run.platform_status = statuses
    run.lock_owner = ""
    run.locked_at = None
    run.save(
        update_fields=[
            "attempt_count",
            "status",
            "platform_status",
            "next_retry_at",
            "last_error",
            "lock_owner",
            "locked_at",
            "updated_at",
        ]
    )
    return outcome


def publish_due_targets(reference_time=None) -> dict:
    now = timezone.localtime(reference_time or timezone.now())
    with process_lock("due-post-tick") as acquired:
        return _publish_due_targets(now, acquired)


def _publish_due_targets(now, acquired) -> dict:
    if acquired:
        ScheduledPostRun.objects.filter(
            is_control_scheduled=True, scheduled_for__lt=_backlog_start(now),
        ).exclude(status__in=ScheduledPostRun.TERMINAL_STATUSES).update(
            status=ScheduledPostRun.STATUS_SKIPPED, next_retry_at=None, lock_owner="", locked_at=None,
            last_error="The one-time post expired after the scheduler recovery window.", updated_at=now,
        )
    success = 0
    failed = 0
    skipped = 0
    backoff = 0
    content_exhausted = 0
    misconfigured = 0
    checked_targets = 0
    processed_runs = 0
    max_runs = _scheduler_max_runs_per_tick()
    targets = (
        PublishingTarget.objects.filter(is_active=True, credential__is_active=True)
        .select_related("credential", "facebook_account", "instagram_account")
        .annotate(last_run_attempt=Max("scheduled_runs__updated_at", filter=Q(scheduled_runs__attempt_count__gt=0)))
        .order_by(F("last_run_attempt").asc(nulls_first=True), "display_name", "pk")
    ) if acquired else ()
    for target in targets:
        checked_targets += 1
        if processed_runs >= max_runs:
            break
        if not _target_has_publish_config(target):
            if not target.drive_folder_id:
                target.last_status = "misconfigured"
                target.last_error = "Drive folder is not configured for this target."
                target.save(update_fields=["last_status", "last_error", "updated_at"])
            elif not _active_platforms(target):
                target.last_status = "misconfigured"
                target.last_error = "No Facebook or Instagram account linked for this target."
                target.save(update_fields=["last_status", "last_error", "updated_at"])
            continue
        try:
            ensure_scheduled_runs(target, now)
            due_runs = list(_run_due_queryset(target, now)[:1])
            if not due_runs:
                continue
            for run in due_runs:
                claimed = _claim_run(run, now)
                if not claimed:
                    continue
                outcome = process_scheduled_run(claimed, now)
                processed_runs += 1
                if outcome == "success":
                    success += 1
                elif outcome == "backoff":
                    skipped += 1
                    backoff += 1
                elif outcome == "content_exhausted":
                    skipped += 1
                    content_exhausted += 1
                elif outcome == "misconfigured":
                    skipped += 1
                    misconfigured += 1
                elif outcome in {"failed"}:
                    failed += 1
                elif outcome in {"skipped", "complete"}:
                    skipped += 1
                if processed_runs >= max_runs:
                    break
        except PublishBackoff as exc:
            target.last_status = "backoff"
            target.last_error = str(exc)
            target.save(update_fields=["last_status", "last_error", "updated_at"])
            skipped += 1
            backoff += 1
        except (PublishingError, DriveConfigError, requests.RequestException) as exc:
            if _is_content_exhausted_error(str(exc)):
                target.last_status = "content_exhausted"
                skipped += 1
                content_exhausted += 1
            else:
                target.last_status = "failed"
                failed += 1
            target.last_error = str(exc)
            target.save(update_fields=["last_status", "last_error", "updated_at"])
    return {
        "success": success,
        "failed": failed,
        "skipped": skipped,
        "backoff": backoff,
        "content_exhausted": content_exhausted,
        "misconfigured": misconfigured,
        "processed_runs": processed_runs,
        "checked_targets": checked_targets,
        "checked_at": now,
    }
