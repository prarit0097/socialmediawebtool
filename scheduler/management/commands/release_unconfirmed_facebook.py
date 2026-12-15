from django.core.management.base import BaseCommand, CommandError

from scheduler.models import PostLog, PublishingTarget, SocialAccount
from scheduler.services.locks import process_lock
from scheduler.services.publishing import FACEBOOK_RETRY_APPROVED, FACEBOOK_UNCERTAIN, _platform_publish_lock_key


class Command(BaseCommand):
    help = "Allow a retry after an operator has verified an unconfirmed Facebook post is absent."

    def add_arguments(self, parser):
        parser.add_argument("--target-id", type=int, required=True)
        parser.add_argument("--drive-file-id", required=True)
        parser.add_argument("--verified-absent", action="store_true")
        parser.add_argument("--apply", action="store_true")

    def handle(self, *args, **options):
        if options["apply"] and not options["verified_absent"]:
            raise CommandError("Verify that the post is absent on the Facebook Page, then pass --verified-absent.")
        try:
            target = PublishingTarget.objects.get(pk=options["target_id"])
        except PublishingTarget.DoesNotExist as exc:
            raise CommandError("Publishing profile not found.") from exc
        with process_lock(_platform_publish_lock_key(target, SocialAccount.FACEBOOK)) as acquired:
            if not acquired:
                raise CommandError("A Facebook publish is active for this profile. Retry after it finishes.")
            logs = target.post_logs.filter(platform=SocialAccount.FACEBOOK, drive_file_id=options["drive_file_id"])
            if logs.filter(status__in=[PostLog.STATUS_SUCCESS, PostLog.STATUS_SKIPPED]).exists():
                raise CommandError("This file already has a terminal Facebook result.")
            held = logs.filter(message__startswith=FACEBOOK_UNCERTAIN)
            count = held.count()
            if options["apply"]:
                for log in held:
                    log.message = f"{FACEBOOK_RETRY_APPROVED} Prior result: {log.message}"
                    log.status = PostLog.STATUS_FAILED
                    log.save(update_fields=["message", "status"])
            self.stdout.write(f"Unconfirmed Facebook records found: {count}. Applied: {options['apply']}.")
