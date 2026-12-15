import logging

from django import forms
from django.conf import settings
from django.contrib import messages
from django.contrib.auth import get_user_model, login, logout
from django.contrib.auth.decorators import login_not_required
from django.core.paginator import Paginator
from django.db.models import Count, Q
from django.http import HttpResponseBadRequest
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_GET, require_http_methods, require_POST

from .control_auth import CONTROL_SESSION, CONTROL_SESSION_SECONDS, ControlLoginForm, control_required, has_control_session
from .models import PublishingTarget, ScheduledPostRun
from .services.drive import DriveConfigError
from .services.one_time_schedule import schedulable_videos, schedule_video
from .services.publishing import PublishingError
from .views import publishing_target_page, workspace_dashboard

logger = logging.getLogger(__name__)

@login_not_required
@never_cache
@require_http_methods(["GET", "POST"])
def control_login(request):
    if request.method == "GET" and has_control_session(request):
        return redirect("scheduler:control_home")
    form = ControlLoginForm(request, request.POST if request.method == "POST" else None)
    if request.method == "POST" and form.is_valid():
        login(request, form.user)
        request.session.cycle_key()
        request.session[CONTROL_SESSION] = {
            "user": form.user.pk, "until": int(timezone.now().timestamp()) + CONTROL_SESSION_SECONDS,
        }
        return redirect("scheduler:control_home")
    return render(request, "scheduler/control_login.html", {"form": form})


@control_required
@require_POST
def control_logout(request):
    logout(request)
    return redirect("scheduler:control_login")


@control_required
@require_GET
def control_home(request):
    workspaces = list(get_user_model().objects.annotate(
        profile_count=Count("publishing_targets", distinct=True),
        active_profiles=Count("publishing_targets", distinct=True, filter=Q(
            publishing_targets__is_active=True, publishing_targets__credential__is_active=True,
            publishing_targets__drive_folder_id__gt="",
        ) & (
            Q(publishing_targets__facebook_account__isnull=False)
            | Q(publishing_targets__instagram_account__isnull=False)
        )),
    ).order_by("username"))
    targets = PublishingTarget.objects.filter(owner__isnull=False).select_related(
        "owner", "credential", "facebook_account", "instagram_account",
    )
    workspace_id = request.GET.get("workspace", "")
    if workspace_id.isdecimal() and len(workspace_id) <= 18:
        targets = targets.filter(owner_id=int(workspace_id))
    query = request.GET.get("q", "").strip()[:120]
    if query:
        targets = targets.filter(
            Q(display_name__icontains=query) | Q(owner__username__icontains=query)
            | Q(facebook_account__name__icontains=query) | Q(instagram_account__username__icontains=query)
        )
    scheduled = ScheduledPostRun.objects.filter(is_control_scheduled=True).select_related("target__owner")
    outstanding = scheduled.exclude(status__in=ScheduledPostRun.TERMINAL_STATUSES)
    queue_page = Paginator(outstanding.order_by("scheduled_for", "pk"), 25).get_page(request.GET.get("queue"))
    return render(request, "scheduler/control_home.html", {
        "workspaces": workspaces, "targets": targets, "query": query,
        "queue": queue_page, "queue_count": queue_page.paginator.count,
        "recent": scheduled.filter(status__in=ScheduledPostRun.TERMINAL_STATUSES).order_by("-updated_at")[:10],
        "workspace_id": workspace_id, "active_count": sum(owner.active_profiles for owner in workspaces),
    })


@control_required
@require_http_methods(["GET", "POST"])
def control_workspace(request, pk):
    if request.method == "POST" and request.POST.get("action") not in {
        "add_token", "sync_credential", "delete_credential", "restore_credential", "run_due_posts", "send_report",
    }:
        return HttpResponseBadRequest("Select a workspace action.")
    return workspace_dashboard(request, get_object_or_404(get_user_model(), pk=pk), control=True)


@control_required
@require_http_methods(["GET", "POST"])
def control_target(request, pk):
    if request.method == "POST" and request.POST.get("action") not in {
        "save", "test_post", "generate_ai_insight", "apply_ai_caption",
    }:
        return HttpResponseBadRequest("Select a profile action.")
    target = get_object_or_404(
        PublishingTarget.objects.select_related("owner", "credential", "facebook_account", "instagram_account"),
        pk=pk, owner__isnull=False,
    )
    return publishing_target_page(request, target, control=True)


class OneTimeVideoForm(forms.Form):
    video = forms.ChoiceField(label="Video from Google Drive")
    scheduled_for = forms.DateTimeField(label="Publish date and time", widget=forms.DateTimeInput(
        attrs={"type": "datetime-local", "step": "60", "aria-describedby": "schedule-time-zone"}, format="%Y-%m-%dT%H:%M",
    ))

    def __init__(self, videos, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["video"].choices = [("", "Select a video")] + [
            (file["id"], file.get("name") or file["id"]) for file in videos
        ]

    def clean_scheduled_for(self):
        return self.cleaned_data["scheduled_for"].replace(second=0, microsecond=0)


@control_required
@require_http_methods(["GET", "POST"])
def control_schedule(request, pk):
    target = get_object_or_404(PublishingTarget.objects.select_related(
        "owner", "credential", "facebook_account", "instagram_account"
    ), pk=pk, owner__isnull=False)
    try:
        videos = schedulable_videos(target)
        issue = ""
    except (PublishingError, DriveConfigError) as exc:
        videos, issue = [], str(exc)
    except Exception:
        logger.warning("Could not load the one-time video list for profile %s", target.pk)
        videos, issue = [], "Google Drive could not load this folder. Try again shortly."
    form = OneTimeVideoForm(videos, request.POST if request.method == "POST" else None)
    if request.method == "POST" and not issue and form.is_valid():
        selected = next(file for file in videos if file["id"] == form.cleaned_data["video"])
        try:
            schedule_video(target, selected, form.cleaned_data["scheduled_for"])
        except (PublishingError, DriveConfigError) as exc:
            form.add_error(None, str(exc))
        else:
            messages.success(request, "Video scheduled. The regular posting times were kept.")
            return redirect(reverse("scheduler:control_home") + "#video-queue")
    return render(request, "scheduler/control_schedule.html", {
        "target": target, "form": form, "issue": issue, "videos": videos,
        "time_zone": settings.TIME_ZONE,
    })


@control_required
@require_POST
def control_cancel(request, pk):
    updated = ScheduledPostRun.objects.filter(
        pk=pk, is_control_scheduled=True, status=ScheduledPostRun.STATUS_PENDING, attempt_count=0,
    ).update(
        status=ScheduledPostRun.STATUS_CANCELED, next_retry_at=None,
        last_error=f"Canceled in Workspace Control by {request.user.get_username()}.", updated_at=timezone.now(),
    )
    if updated:
        messages.success(request, "One-time video schedule canceled.")
    else:
        messages.error(request, "This post has already started or is no longer queued.")
    return redirect(reverse("scheduler:control_home") + "#video-queue")
