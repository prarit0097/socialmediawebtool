import logging
import time
from datetime import timedelta

from django.conf import settings
from django.core.management.base import BaseCommand
from django.utils import timezone

from scheduler.models import DailyReportLog
from scheduler.services.locks import process_lock
from scheduler.services.publishing import publish_due_targets
from scheduler.services.telegram import send_daily_report


logger = logging.getLogger(__name__)


def _should_send_daily_report(now) -> bool:
    if now.hour < settings.REPORT_HOUR:
        return False
    report_date = now.date() - timedelta(days=1)
    report_log = DailyReportLog.objects.filter(report_date=report_date).first()
    if not report_log or not report_log.sent_at:
        return True
    return timezone.localtime(report_log.sent_at).date() != now.date()


class Command(BaseCommand):
    help = "Continuously poll for due posts and send the daily Telegram report."

    def _write_heartbeat(self, message: str) -> None:
        logger.warning(message)

    def handle(self, *args, **options):
        with process_lock("continuous-scheduler") as acquired:
            if not acquired:
                self.stderr.write("Another scheduler instance is already running.")
                return
            self._poll()

    def _poll(self):
        self._write_heartbeat(self.style.SUCCESS("Scheduler started. Press Ctrl+C to stop."))
        while True:
            now = timezone.localtime()
            result = publish_due_targets(reference_time=now)
            self._write_heartbeat(
                (
                    f"Scheduler heartbeat {result['checked_at']}: "
                    f"checked={result['checked_targets']} success={result['success']} "
                    f"failed={result['failed']} skipped={result['skipped']} "
                    f"backoff={result['backoff']} content_exhausted={result['content_exhausted']} "
                    f"misconfigured={result.get('misconfigured', 0)} processed_runs={result.get('processed_runs', 0)}"
                )
            )
            if _should_send_daily_report(timezone.localtime()):
                try:
                    send_daily_report()
                except Exception as exc:
                    self.stderr.write(f"Daily report failed: {exc}")
                    self.stderr.flush()
            time.sleep(settings.SCHEDULER_POLL_SECONDS)
