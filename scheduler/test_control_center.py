from datetime import time, timedelta
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.core.management import call_command
from django.db import connection
from django.test import Client, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from .control_auth import CONTROL_GROUP, CONTROL_SESSION
from .models import MetaCredential, PostLog, PublishingTarget, ScheduledPostRun, SocialAccount
from .services.publishing import pick_next_shared_file, publish_due_targets, queue_manual_publish


@override_settings(
    CONTROL_CENTER_ALLOWED_EMAILS=("operator@example.com", "other-operator@example.com"),
    SECURE_SSL_REDIRECT=False,
    GOOGLE_DRIVE_OWNER_FOLDERS={},
    PASSWORD_HASHERS=["django.contrib.auth.hashers.MD5PasswordHasher"],
)
class WorkspaceControlTests(TestCase):
    password = "fixture-password"
    video = {"id": "chosen", "name": "Chosen reel.mp4", "mimeType": "video/mp4"}
    other_video = {"id": "other", "name": "Other reel.mp4", "mimeType": "video/mp4"}

    @classmethod
    def setUpTestData(cls):
        users = get_user_model().objects
        cls.operator = users.create_user("operator", "operator@example.com", cls.password)
        cls.admin = users.get(username="admin")
        cls.admin.email = "admin@example.com"
        cls.admin.set_password(cls.password)
        cls.admin.save(update_fields=["email", "password"])
        cls.second = users.create_user("second")
        cls.credential = MetaCredential.objects.create(owner=cls.second, label="Second token", access_token="fixture")
        cls.account = SocialAccount.objects.create(
            credential=cls.credential, platform=SocialAccount.FACEBOOK, external_id="fixture", name="MovieMood",
        )
        cls.target = PublishingTarget.objects.create(
            owner=cls.second, credential=cls.credential, sync_key="fixture", display_name="MovieMood",
            facebook_account=cls.account, drive_folder_id="second-folder", posts_per_day=1, posting_times=["23:00"],
        )
        call_command("grant_control_access", cls.operator.email, verbosity=0)

    def setUp(self):
        cache.clear()
        self.home = reverse("scheduler:control_home")
        self.login = reverse("scheduler:control_login")
        self.schedule = reverse("scheduler:control_schedule", args=[self.target.pk])
        self.when = (timezone.localtime() + timedelta(days=1)).replace(hour=10, minute=0, second=0, microsecond=0)

    def sign_in(self, email="OPERATOR@example.com"):
        return self.client.post(self.login, {"email": email, "password": self.password})

    def test_setup_does_not_open_transaction_while_waiting_for_password(self):
        transaction_depth = len(connection.atomic_blocks)
        email = "other-operator@example.com"

        def enter_password(prompt):
            self.assertEqual(len(connection.atomic_blocks), transaction_depth)
            return self.password

        with patch("scheduler.management.commands.grant_control_access.getpass", side_effect=enter_password):
            call_command("grant_control_access", email, create_user="new-control-operator", verbosity=0)
        account = get_user_model().objects.get(email=email)
        self.assertTrue(account.check_password(self.password))
        self.assertTrue(account.groups.filter(name=CONTROL_GROUP).exists())

    def test_regular_superuser_session_and_unapproved_email_cannot_enter(self):
        self.admin.groups.add(self.operator.groups.get(name=CONTROL_GROUP))
        self.client.force_login(self.admin)
        self.assertRedirects(self.client.get(self.home), self.login)
        self.assertEqual(self.client.post(self.schedule).status_code, 403)
        self.assertContains(self.sign_in(self.admin.email), "Sign-in failed")
        self.assertNotIn(CONTROL_SESSION, self.client.session)

    def test_allowlisted_login_requires_grant_and_csrf(self):
        ungranted = get_user_model().objects.create_user("other", "other-operator@example.com", self.password)
        self.assertContains(self.sign_in(ungranted.email), "Sign-in failed")
        self.assertEqual(Client(enforce_csrf_checks=True).post(self.login).status_code, 403)
        self.assertRedirects(self.sign_in(), self.home)
        call_command("grant_control_access", self.operator.email, revoke=True, verbosity=0)
        self.assertRedirects(self.client.get(self.home), self.login)

    def test_workspaces_are_dynamic_and_regular_profile_route_stays_owner_scoped(self):
        self.assertRedirects(self.sign_in(), self.home)
        get_user_model().objects.create_user("future-workspace")
        response = self.client.get(self.home)
        for value in ("admin", "second", "future-workspace", "MovieMood", self.schedule):
            self.assertContains(response, value)
        other_workspace = reverse("scheduler:control_workspace", args=[self.admin.pk])
        response = self.client.post(other_workspace, {"action": "delete_credential", "credential_id": self.credential.pk})
        self.assertEqual(response.status_code, 404)
        self.assertEqual(self.client.get(reverse("scheduler:target_detail", args=[self.target.pk])).status_code, 404)
        with patch("scheduler.views.build_target_health", return_value={}):
            self.assertContains(self.client.get(reverse("scheduler:control_workspace", args=[self.second.pk])), "MovieMood")
            self.assertContains(self.client.get(reverse("scheduler:control_target", args=[self.target.pk])), "Schedule a video")

    def test_opening_control_pages_keeps_settings_and_posting_queue_intact(self):
        self.target.scheduled_runs.create(scheduled_for=self.when)
        self.sign_in()
        snapshot_models = (MetaCredential, PublishingTarget, ScheduledPostRun, PostLog)
        before = [list(model.objects.order_by("pk").values()) for model in snapshot_models]
        workspace = reverse("scheduler:control_workspace", args=[self.second.pk])
        target = reverse("scheduler:control_target", args=[self.target.pk])
        with (
            patch("scheduler.services.health.list_folder_files", return_value=[self.video]),
            patch("scheduler.services.one_time_schedule.list_folder_files", return_value=[self.video]),
            patch("scheduler.views.publish_due_targets") as publish,
            patch("scheduler.views.send_daily_report") as report,
        ):
            for page in (self.home, workspace, target, self.schedule):
                with self.subTest(page=page):
                    response = self.client.get(page, {"action": "run_due_posts"})
                    self.assertEqual(response.status_code, 200)
            self.assertEqual(self.client.post(workspace, {"action": "unknown"}).status_code, 400)
            self.assertEqual(self.client.post(target, {"is_active": ""}).status_code, 400)
            self.assertEqual(self.client.post(target, {"action": "unknown"}).status_code, 400)
            publish.assert_not_called()
            report.assert_not_called()
        self.assertEqual([list(model.objects.order_by("pk").values()) for model in snapshot_models], before)

    @patch("scheduler.services.one_time_schedule.list_folder_files")
    def test_schedule_rejects_foreign_files_and_recurring_time_then_reserves_video(self, list_files):
        list_files.return_value = [self.video, self.other_video, {"id": "photo", "mimeType": "image/jpeg"}]
        self.sign_in()
        self.assertContains(self.client.get(self.schedule), "Chosen reel.mp4")
        date_value = self.when.strftime("%Y-%m-%dT%H:%M")
        self.assertContains(self.client.post(self.schedule, {"video": "photo", "scheduled_for": date_value}), "Select a valid choice")
        conflicting = self.when.replace(hour=23).strftime("%Y-%m-%dT%H:%M")
        self.assertContains(self.client.post(self.schedule, {"video": "chosen", "scheduled_for": conflicting}), "recurring slot")
        self.assertFalse(self.target.scheduled_runs.exists())
        self.assertRedirects(self.client.post(self.schedule, {"video": "chosen", "scheduled_for": date_value}), self.home + "#video-queue")
        run = self.target.scheduled_runs.get(is_control_scheduled=True)
        self.assertEqual(run.scheduled_for, self.when)
        self.target.refresh_from_db()
        self.assertEqual(self.target.posting_times, ["23:00"])
        immediate = queue_manual_publish(self.target)
        with patch("scheduler.services.publishing.list_folder_files", return_value=list_files.return_value[:2]):
            self.assertEqual(pick_next_shared_file(self.target), self.other_video)
            self.assertContains(self.client.get(self.home), "Chosen reel.mp4")
            self.client.post(reverse("scheduler:control_cancel", args=[immediate.pk]))
            immediate.refresh_from_db()
            self.assertEqual(immediate.status, ScheduledPostRun.STATUS_PENDING)
            self.client.post(reverse("scheduler:control_cancel", args=[run.pk]))
            run.refresh_from_db()
            self.assertEqual(run.status, ScheduledPostRun.STATUS_CANCELED)
            self.assertEqual(pick_next_shared_file(self.target), self.video)

    @patch("scheduler.services.one_time_schedule.list_folder_files")
    @patch("scheduler.services.publishing.list_folder_files")
    @patch("scheduler.services.publishing._publish_to_facebook", return_value="test-published")
    def test_existing_worker_publishes_selected_file_when_due(self, publish, scheduler_files, schedule_files):
        scheduler_files.return_value = [self.other_video, self.video]
        schedule_files.return_value = [self.video]
        self.sign_in()
        self.client.post(self.schedule, {"video": "chosen", "scheduled_for": self.when.strftime("%Y-%m-%dT%H:%M")})
        run = self.target.scheduled_runs.get()
        with (
            patch("scheduler.services.publishing.build_caption", return_value="Test caption"),
            patch("scheduler.services.publishing.evaluate_publish_readiness") as compliance,
        ):
            compliance.return_value.is_blocked = False
            compliance.return_value.warnings = []
            self.assertEqual(publish_due_targets(self.when - timedelta(minutes=1))["processed_runs"], 0)
            self.assertEqual(publish_due_targets(self.when)["success"], 1)
        publish.assert_called_once_with(self.target, self.video)
        run.refresh_from_db()
        self.assertEqual(run.status, ScheduledPostRun.STATUS_SUCCESS)
