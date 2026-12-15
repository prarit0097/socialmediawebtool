from datetime import datetime, timedelta
from io import StringIO
from pathlib import Path
import tempfile
from unittest.mock import patch

import requests
from django.contrib.auth import get_user_model
from django.core.management import call_command
from django.db import connection
from django.db.migrations.executor import MigrationExecutor
from django.test import TestCase, SimpleTestCase, TransactionTestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from scheduler.models import MetaCredential, PostLog, PublishingTarget, ScheduledPostRun, SocialAccount
from scheduler.services.meta import _fetch_pages
from scheduler.services.multipart import MultipartUpload
from scheduler.services.publishing import _is_instagram_file_failure, PublishUncertain, PublishingError, publish_due_targets, publish_platform
from scheduler.services.telegram import build_daily_report_message


class ExistingQueueUpgradeTests(TransactionTestCase):
    old_migration = ("scheduler", "0008_assign_admin_owner")
    new_migration = ("scheduler", "0010_scheduledpostrun_is_control_scheduled")

    def test_upgrade_keeps_run_state_and_resumes_only_the_unfinished_platform(self):
        executor = MigrationExecutor(connection)
        self.addCleanup(lambda: MigrationExecutor(connection).migrate([self.new_migration]))
        executor.migrate([self.old_migration])
        legacy = executor.loader.project_state([self.old_migration]).apps
        Credential = legacy.get_model("scheduler", "MetaCredential")
        Account = legacy.get_model("scheduler", "SocialAccount")
        Target = legacy.get_model("scheduler", "PublishingTarget")
        Run = legacy.get_model("scheduler", "ScheduledPostRun")
        Log = legacy.get_model("scheduler", "PostLog")

        credential = Credential.objects.create(label="Existing")
        facebook = Account.objects.create(credential=credential, platform="facebook", external_id="existing-fb", access_token="test")
        instagram = Account.objects.create(credential=credential, platform="instagram", external_id="existing-ig", access_token="test")
        target = Target.objects.create(
            credential=credential, facebook_account=facebook, instagram_account=instagram,
            display_name="Existing profile", sync_key="existing-profile", drive_folder_id="existing-folder",
            default_caption="Existing caption", posts_per_day=4,
            posting_times=["08:00", "09:00", "10:00", "11:00"], is_active=True,
        )
        day = timezone.localdate()
        slot = timezone.make_aware(datetime.combine(day, datetime.min.time()).replace(hour=9))
        common = {"target": target, "drive_mime_type": "image/jpeg"}
        completed = Run.objects.create(
            **common, scheduled_for=slot - timedelta(hours=1), status="success",
            drive_file_id="finished", platform_status={"facebook": "success", "instagram": "success"},
        )
        next_retry = slot + timedelta(minutes=20)
        retry = Run.objects.create(
            **common, scheduled_for=slot, status="partial_success", attempt_count=1, next_retry_at=next_retry,
            drive_file_id="partial", drive_file_name="Partial.jpg", platform_status={"facebook": "success"},
        )
        Log.objects.create(
            target=target, scheduled_run=retry, platform="facebook", scheduled_for=slot,
            drive_file_id="partial", status="success", meta_creation_id="existing-post", published_at=slot,
        )
        in_flight = Run.objects.create(
            **common, scheduled_for=slot + timedelta(hours=1), status="running",
            locked_at=slot + timedelta(hours=1, minutes=1), lock_owner="old-worker",
            drive_file_id="in-flight", platform_status={"facebook": "success"},
        )
        Log.objects.create(
            target=target, scheduled_run=in_flight, platform="facebook", scheduled_for=in_flight.scheduled_for,
            drive_file_id="in-flight", status="success", meta_creation_id="existing-in-flight",
            published_at=in_flight.scheduled_for,
        )
        pending = Run.objects.create(**common, scheduled_for=slot + timedelta(hours=2), status="pending")
        before_runs = list(Run.objects.order_by("pk").values())
        before_logs = list(Log.objects.order_by("pk").values())
        before_target = Target.objects.values().get(pk=target.pk)
        MigrationExecutor(connection).migrate([self.new_migration])

        self.assertEqual(list(Run.objects.order_by("pk").values()), before_runs)
        self.assertEqual(list(Log.objects.order_by("pk").values()), before_logs)
        self.assertEqual(Target.objects.values().get(pk=target.pk), before_target)
        self.assertFalse(ScheduledPostRun.objects.filter(is_manual=True).exists())
        self.assertFalse(ScheduledPostRun.objects.filter(is_control_scheduled=True).exists())
        # An insert using the previous ORM still succeeds on the expanded schema.
        older_insert = Run.objects.create(**common, scheduled_for=slot + timedelta(days=1))
        older_run = ScheduledPostRun.objects.get(pk=older_insert.pk)
        self.assertFalse(older_run.is_manual)
        self.assertFalse(older_run.is_control_scheduled)

        with override_settings(PUBLIC_APP_BASE_URL="https://example.com"), patch(
            "scheduler.services.publishing.list_folder_files", return_value=[
                {"id": "partial", "name": "Partial.jpg", "mimeType": "image/jpeg"},
                {"id": "in-flight", "name": "In flight.jpg", "mimeType": "image/jpeg"},
            ]
        ), patch("scheduler.services.publishing._publish_to_facebook") as publish_facebook, patch(
            "scheduler.services.publishing._publish_to_instagram", return_value="instagram-post"
        ) as publish_instagram:
            self.assertEqual(publish_due_targets(reference_time=next_retry - timedelta(seconds=1))["processed_runs"], 0)
            publish_instagram.assert_not_called()
            self.assertEqual(publish_due_targets(reference_time=next_retry)["success"], 1)
            self.assertEqual(publish_instagram.call_args.args[1]["id"], "partial")
            self.assertEqual(publish_due_targets(reference_time=in_flight.locked_at + timedelta(minutes=5))["processed_runs"], 0)
            self.assertEqual(ScheduledPostRun.objects.get(pk=in_flight.pk).lock_owner, "old-worker")
            self.assertEqual(publish_due_targets(reference_time=in_flight.locked_at + timedelta(minutes=31))["success"], 1)
            self.assertEqual(publish_instagram.call_args.args[1]["id"], "in-flight")
            self.assertEqual(publish_instagram.call_count, 2)
            publish_facebook.assert_not_called()

        self.assertEqual(ScheduledPostRun.objects.get(pk=completed.pk).status, "success")
        self.assertEqual(ScheduledPostRun.objects.get(pk=retry.pk).status, "success")
        self.assertEqual(ScheduledPostRun.objects.get(pk=in_flight.pk).status, "success")
        self.assertEqual(ScheduledPostRun.objects.get(pk=pending.pk).status, "pending")


class PostingRolloutTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user(username="editor")
        credential = MetaCredential.objects.create(owner=self.user, label="Meta")
        page = credential.accounts.create(platform="facebook", external_id="page", access_token="test")
        self.target = PublishingTarget.objects.create(
            owner=self.user, credential=credential, facebook_account=page, sync_key="fb:page",
            display_name="Page", posting_times=["09:00"], drive_folder_id="approved",
            default_caption="Example", is_active=True,
        )

    @override_settings(SECURE_SSL_REDIRECT=False)
    def test_schedule_save_cancels_old_retry_and_preserves_manual_and_successful_runs(self):
        self.client.force_login(self.user)
        today = timezone.localdate()
        slot = timezone.make_aware(datetime.combine(today, datetime.min.time()).replace(hour=9))
        retry = self.target.scheduled_runs.create(scheduled_for=slot, status=ScheduledPostRun.STATUS_BACKOFF)
        manual = self.target.scheduled_runs.create(scheduled_for=slot + timedelta(seconds=22), is_manual=True)
        success = self.target.scheduled_runs.create(scheduled_for=slot - timedelta(days=1), status=ScheduledPostRun.STATUS_SUCCESS)
        response = self.client.post(reverse("scheduler:target_detail", args=[self.target.pk]), {
            "action": "save", "drive_folder_id": "approved", "posts_per_day": "1",
            "posting_times_json": '["12:15"]', "posting_window_start": "09:00",
            "posting_window_end": "18:00", "is_active": "on",
        })
        self.assertEqual(response.status_code, 302)
        retry.refresh_from_db()
        manual.refresh_from_db()
        success.refresh_from_db()
        self.assertEqual(retry.status, ScheduledPostRun.STATUS_CANCELED)
        self.assertEqual(manual.status, ScheduledPostRun.STATUS_PENDING)
        self.assertEqual(success.status, ScheduledPostRun.STATUS_SUCCESS)

    def test_durable_manual_run_is_processed_by_scheduler(self):
        before_schedule = timezone.make_aware(datetime.combine(timezone.localdate(), datetime.min.time())) + timedelta(minutes=1)
        manual = self.target.scheduled_runs.create(scheduled_for=before_schedule, is_manual=True)
        with patch("scheduler.services.publishing.list_folder_files", return_value=[
            {"id": "photo", "name": "Photo.jpg", "mimeType": "image/jpeg"},
        ]), patch("scheduler.services.publishing._publish_to_facebook", return_value="fb-id"):
            publish_due_targets(reference_time=manual.scheduled_for)
        manual.refresh_from_db()
        self.assertEqual(manual.status, ScheduledPostRun.STATUS_SUCCESS)

    def test_unconfirmed_facebook_upload_blocks_repeat_for_same_file(self):
        media = {"id": "photo", "name": "Photo.jpg", "mimeType": "image/jpeg"}
        with patch("scheduler.services.publishing._publish_to_facebook", side_effect=PublishUncertain("Timeout")) as publish:
            with self.assertRaises(PublishUncertain):
                publish_platform(self.target, SocialAccount.FACEBOOK, file_obj=media)
            with self.assertRaisesMessage(PublishingError, "Facebook publish unconfirmed"):
                publish_platform(self.target, SocialAccount.FACEBOOK, file_obj=media)
        publish.assert_called_once()
        self.assertEqual(self.target.post_logs.get().status, PostLog.STATUS_FAILED)
        call_command(
            "release_unconfirmed_facebook", target_id=self.target.pk, drive_file_id="photo",
            verified_absent=True, apply=True, stdout=StringIO(),
        )
        with patch("scheduler.services.publishing._publish_to_facebook", return_value="fb-id"):
            publish_platform(self.target, SocialAccount.FACEBOOK, file_obj=media)
        self.assertTrue(self.target.post_logs.filter(status=PostLog.STATUS_SUCCESS).exists())

    @override_settings(AI_API_KEY="")
    def test_report_flags_missed_schedule_even_without_a_post_log(self):
        now = timezone.localtime()
        yesterday = now.date() - timedelta(days=1)
        PublishingTarget.objects.filter(pk=self.target.pk).update(created_at=now - timedelta(days=3))
        report = build_daily_report_message(yesterday)
        self.assertIn("Overall health: Attention needed", report)
        self.assertIn("Scheduled slots completed: 0/1", report)


    @override_settings(PUBLIC_APP_BASE_URL="https://example.com", SCHEDULER_PARTIAL_MAX_ATTEMPTS=3)
    def test_historic_instagram_container_failures_hold_only_that_video(self):
        instagram = self.target.credential.accounts.create(
            platform="instagram", external_id="ig-video", access_token="test",
        )
        self.target.instagram_account = instagram
        self.target.posting_times = ["23:00"]
        self.target.save(update_fields=["instagram_account", "posting_times"])
        slot = timezone.make_aware(datetime.combine(timezone.localdate(), datetime.min.time()).replace(hour=10))
        stuck = self.target.scheduled_runs.create(
            scheduled_for=slot, status=ScheduledPostRun.STATUS_BACKOFF, next_retry_at=slot,
            drive_file_id="blocked", drive_file_name="Blocked.mp4", drive_mime_type="video/mp4",
        )
        self.target.post_logs.create(
            platform="facebook", scheduled_for=slot, drive_file_id="blocked", status=PostLog.STATUS_SUCCESS,
        )
        for message in (
            "Instagram container failed with status ERROR.",
            "Retrying existing uncertain Instagram container. Meta error details: code=1, subcode=2207085",
            "Retrying existing uncertain Instagram container. Meta error details: code=1, subcode=2207085",
        ):
            self.target.post_logs.create(
                platform="instagram", scheduled_for=slot, drive_file_id="blocked",
                status=PostLog.STATUS_FAILED, message=message,
            )
        next_slot = slot + timedelta(hours=1)
        following = self.target.scheduled_runs.create(scheduled_for=next_slot)
        media = [
            {"id": "blocked", "name": "Blocked.mp4", "mimeType": "video/mp4", "size": "1024"},
            {"id": "next", "name": "Next.mp4", "mimeType": "video/mp4", "size": "1024"},
        ]
        with patch("scheduler.services.publishing.list_folder_files", return_value=media), patch(
            "scheduler.services.publishing._publish_to_facebook", return_value="new-fb",
        ) as facebook, patch("scheduler.services.publishing._publish_to_instagram", return_value="new-ig") as inst:
            self.assertEqual(publish_due_targets(reference_time=slot)["skipped"], 1)
            facebook.assert_not_called()
            inst.assert_not_called()
            self.assertEqual(publish_due_targets(reference_time=next_slot)["success"], 1)
            self.assertEqual(facebook.call_args.args[1]["id"], "next")
            self.assertEqual(inst.call_args.args[1]["id"], "next")
        stuck.refresh_from_db()
        following.refresh_from_db()
        self.assertEqual(stuck.status, ScheduledPostRun.STATUS_SKIPPED)
        self.assertEqual(following.drive_file_id, "next")
        self.assertEqual(
            self.target.post_logs.filter(
                platform="instagram", drive_file_id="blocked", status=PostLog.STATUS_SKIPPED,
            ).count(),
            1,
        )


class IntegrationContractTests(SimpleTestCase):
    def test_instagram_hold_excludes_account_errors_and_uncertain_writes(self):
        for message in (
            "Application request limit reached. Meta error details: code=4, subcode=2207085",
            "Error validating access token. Meta error details: code=190, subcode=2207085",
            "Authorization Error while checking the container",
            "Instagram container publish state is uncertain after timeout",
            "Instagram action limit subcode=2207051",
        ):
            with self.subTest(message=message):
                self.assertFalse(_is_instagram_file_failure(message))

    def test_page_pagination_uses_cursors_and_configured_endpoint(self):
        with patch("scheduler.services.meta._graph_get", side_effect=[
            {"data": [{"id": "first"}], "paging": {"next": "next", "cursors": {"after": "cursor"}}},
            {"data": [{"id": "second"}]},
        ]) as graph_get:
            self.assertEqual([page["id"] for page in _fetch_pages("token")], ["first", "second"])
        self.assertEqual(graph_get.call_args.args[0], "/me/accounts")
        self.assertEqual(graph_get.call_args.args[2]["after"], "cursor")

    def test_multipart_is_deferred_and_has_correct_content_length(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "video.mp4"
            path.write_bytes(b"video-content")
            with path.open("rb") as media:
                body = MultipartUpload({"caption": "Sample"}, "source", (path.name, media, "video/mp4"))
                request = requests.Request(
                    "POST", "https://example.com", data=body, headers={"Content-Type": body.content_type}
                ).prepare()
                self.assertEqual(media.tell(), 0)
                wire = b"".join(request.body)
        self.assertEqual(int(request.headers["Content-Length"]), len(wire))
        self.assertIn(b"name=\"source\"; filename=\"video.mp4\"", wire)
        self.assertIn(b"video-content", wire)
