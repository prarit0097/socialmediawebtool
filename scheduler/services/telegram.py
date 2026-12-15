from __future__ import annotations

from datetime import datetime, timedelta
import re

import requests
from django.conf import settings
from django.utils import timezone

from scheduler.models import DailyReportLog, PostLog, PublishingTarget, ScheduledPostRun
from scheduler.services.ai import ai_is_configured, build_ai_report_summary
from scheduler.services.locks import process_lock
from scheduler.services.publishing import get_daily_slots

TELEGRAM_MESSAGE_MAX_LENGTH = 3900


def _day_bounds(report_date):
    start = timezone.make_aware(datetime.combine(report_date, datetime.min.time()))
    end = start + timedelta(days=1)
    return start, end


def _target_day_stats(target, report_date):
    start, end = _day_bounds(report_date)
    success_logs = list(
        target.post_logs.filter(
            status=PostLog.STATUS_SUCCESS,
            published_at__gte=start,
            published_at__lt=end,
        ).values("platform", "drive_file_name", "published_at")
    )
    failed_logs = list(
        target.post_logs.filter(
            status=PostLog.STATUS_FAILED,
            created_at__gte=start,
            created_at__lt=end,
        ).values("platform", "drive_file_name", "message", "created_at")
    )
    return success_logs, failed_logs


def _target_schedule_stats(target, start, end):
    runs = dict(target.scheduled_runs.filter(
        scheduled_for__gte=start, scheduled_for__lt=end, is_manual=False
    ).values_list("scheduled_for", "status"))
    expected = set(runs)
    platforms = set()
    if target.facebook_account_id:
        platforms.add("facebook")
    if target.instagram_account_id:
        platforms.add("instagram")
    if target.credential.is_active and target.drive_folder_id and platforms:
        expected.update(slot for slot in get_daily_slots(target, start) if slot >= target.created_at)
    expected.difference_update(slot for slot, status in runs.items() if status == ScheduledPostRun.STATUS_CANCELED)
    successful = {}
    logs = target.post_logs.filter(
        scheduled_for__gte=start, scheduled_for__lt=end, published_at__lt=end, status=PostLog.STATUS_SUCCESS
    ).values_list("scheduled_for", "platform")
    for slot, platform in logs:
        successful.setdefault(slot, set()).add(platform)
    complete = sum(bool(platforms) and platforms <= successful.get(slot, set()) for slot in expected)
    return len(expected), complete


def _short_reason(message: str, limit: int = 120) -> str:
    text = (message or "").replace("\n", " ").strip()
    markers = [
        "Possible causes:",
        "Diagnostics:",
    ]
    for marker in markers:
        if marker in text:
            text = text.split(marker, 1)[0].strip(" |")
    text = re.sub(r"https?://\S+", "[url removed]", text)
    return text[:limit].rstrip()


def _format_time(timestamp) -> str:
    return timezone.localtime(timestamp).strftime("%d %b %Y, %I:%M %p") if timestamp else "-"


def _format_success_timeline(logs, success_field: str) -> str:
    if not logs:
        return "No successful posts"
    sorted_logs = sorted(logs, key=lambda entry: entry.get(success_field) or timezone.now())
    times = " | ".join(_format_time(log.get(success_field)) for log in sorted_logs if log.get(success_field))
    return f"Published at: {times}" if times else "No successful posts"


def _format_failure_summary(logs, fallback_field: str) -> list[str]:
    if not logs:
        return []

    sorted_logs = sorted(logs, key=lambda entry: entry.get(fallback_field) or timezone.now())
    latest_log = sorted_logs[-1]
    lines = [f"  Failed attempts: {len(sorted_logs)}"]
    lines.append(f"  Last failed at: {_format_time(latest_log.get(fallback_field))}")
    reason = _short_reason(latest_log.get("message", ""))
    if reason:
        lines.append(f"  Last issue: {reason}")
    return lines


def _build_platform_section(label: str, success_logs, failed_logs) -> list[str]:
    lines = []
    success_count = len(success_logs)
    failed_count = len(failed_logs)
    status_bits = [f"{success_count} successful post{'s' if success_count != 1 else ''}"]
    if failed_count:
        status_bits.append(f"{failed_count} failed attempt{'s' if failed_count != 1 else ''}")
    lines.append(f"- {label}: {', '.join(status_bits)}")
    lines.append(f"  {_format_success_timeline(success_logs, 'published_at')}")
    lines.extend(_format_failure_summary(failed_logs, "created_at"))
    return lines


def build_daily_report_message(report_date):
    now = timezone.localtime()
    active_targets = list(PublishingTarget.objects.filter(is_active=True).select_related("credential").order_by("display_name"))
    active_targets_count = len(active_targets)
    targets_with_activity = 0
    total_success = 0
    total_failed = 0
    total_expected = 0
    total_complete = 0
    activity_targets = []
    start, end = _day_bounds(report_date)

    for target in active_targets:
        success_logs, failed_logs = _target_day_stats(target, report_date)
        success_count = len(success_logs)
        failed_count = len(failed_logs)
        if success_count or failed_count:
            targets_with_activity += 1
        total_success += success_count
        total_failed += failed_count

        expected, complete = _target_schedule_stats(target, start, end)
        total_expected += expected
        total_complete += complete
        if success_count or failed_count or expected:
            activity_targets.append(
                {
                    "name": target.display_name,
                    "expected": expected,
                    "complete": complete,
                    "facebook_success_logs": [dict(log) for log in success_logs if log["platform"] == "facebook"],
                    "facebook_failed_logs": [dict(log) for log in failed_logs if log["platform"] == "facebook"],
                    "instagram_success_logs": [dict(log) for log in success_logs if log["platform"] == "instagram"],
                    "instagram_failed_logs": [dict(log) for log in failed_logs if log["platform"] == "instagram"],
                }
            )

    quiet_targets = active_targets_count - targets_with_activity
    incomplete = total_expected - total_complete
    health_line = "Healthy" if total_expected or total_success else "No scheduled activity"
    if (total_failed or incomplete) and (total_success or total_complete):
        health_line = "Partial issues"
    elif total_failed or incomplete:
        health_line = "Attention needed"

    lines = [
        "SOCIAL POSTING REPORT",
        f"Report Date: {report_date:%d %b %Y}",
        f"Generated At: {now:%d %b %Y, %I:%M %p}",
        "",
        "OVERVIEW",
        f"- Overall health: {health_line}",
        f"- Active targets: {active_targets_count}",
        f"- Targets with activity: {targets_with_activity}",
        f"- Successful publishes: {total_success}",
        f"- Failed publishes: {total_failed}",
        f"- Scheduled slots completed: {total_complete}/{total_expected}",
        f"- Incomplete scheduled slots: {incomplete}",
        f"- Quiet targets: {quiet_targets}",
    ]

    if activity_targets:
        lines.extend(["", "ACTIVITY DETAILS", ""])
        for index, item in enumerate(activity_targets, start=1):
            lines.append(f"TARGET {index}")
            lines.append(item["name"])
            if item["expected"]:
                lines.append(f"- Scheduled slots completed: {item['complete']}/{item['expected']}")
            lines.extend(_build_platform_section("Facebook", item["facebook_success_logs"], item["facebook_failed_logs"]))
            lines.extend(_build_platform_section("Instagram", item["instagram_success_logs"], item["instagram_failed_logs"]))
            lines.append("")

    if quiet_targets:
        lines.extend(["", f"NOTE: {quiet_targets} active target(s) had no posting activity on this date."])

    if not active_targets:
        lines.extend(["", "No active targets configured."])

    if ai_is_configured():
        try:
            ai_summary = build_ai_report_summary(report_date, lines)
        except Exception:
            ai_summary = ""
        if ai_summary:
            lines.extend(["", "AI SUMMARY", ai_summary])

    return "\n".join(lines)


def _split_telegram_message(message: str, limit: int = TELEGRAM_MESSAGE_MAX_LENGTH) -> list[str]:
    text = (message or "").strip()
    if not text:
        return [""]
    if len(text) <= limit:
        return [text]

    chunks: list[str] = []
    remaining = text
    while remaining:
        if len(remaining) <= limit:
            chunks.append(remaining)
            break
        split_at = remaining.rfind("\n", 0, limit + 1)
        if split_at <= 0:
            split_at = remaining.rfind(" ", 0, limit + 1)
        if split_at <= 0:
            split_at = limit
        chunk = remaining[:split_at].rstrip()
        if chunk:
            chunks.append(chunk)
        remaining = remaining[split_at:].lstrip()
    return chunks or [text[:limit]]


def send_telegram_message(message: str) -> None:
    if not settings.TELEGRAM_BOT_TOKEN or not settings.TELEGRAM_CHAT_ID:
        raise ValueError("Telegram bot token or chat ID is not configured.")
    for chunk in _split_telegram_message(message):
        try:
            response = requests.post(
                f"https://api.telegram.org/bot{settings.TELEGRAM_BOT_TOKEN}/sendMessage",
                json={"chat_id": settings.TELEGRAM_CHAT_ID, "text": chunk},
                timeout=30,
            )
            response.raise_for_status()
        except requests.RequestException as exc:
            status = exc.response.status_code if exc.response is not None else "unconfirmed"
            raise RuntimeError(f"Telegram report delivery failed ({status}).") from None


def send_daily_report(force=False, report_date=None):
    now = timezone.localtime()
    report_date = report_date or (now.date() - timedelta(days=1))
    with process_lock(f"telegram-report:{report_date}") as acquired:
        if not acquired:
            return {"status_message": f"Report for {report_date:%Y-%m-%d} is already being sent."}
        return _send_daily_report(report_date, now, force)


def _send_daily_report(report_date, now, force):
    report_log, _ = DailyReportLog.objects.get_or_create(report_date=report_date)
    already_sent_today = False
    if report_log.sent_at:
        already_sent_today = timezone.localtime(report_log.sent_at).date() == now.date()
    if already_sent_today and not force:
        return {"status_message": f"Report for {report_date:%Y-%m-%d} was already sent."}
    message = build_daily_report_message(report_date)
    send_telegram_message(message)
    report_log.sent_at = timezone.now()
    report_log.status = "sent"
    report_log.telegram_chat_id = settings.TELEGRAM_CHAT_ID
    report_log.message = message
    report_log.save()
    return {"status_message": f"Report sent for {report_date:%Y-%m-%d}."}
