from pathlib import Path

from django.db.models import Count, Q
from django.db import transaction
from django.http import FileResponse, HttpResponse
from django.conf import settings
from django.core.signing import BadSignature, SignatureExpired, TimestampSigner
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.contrib.auth import login as auth_login, logout as auth_logout
from django.contrib.auth.forms import AuthenticationForm
from django.shortcuts import get_object_or_404, redirect, render
from django.views.decorators.http import require_http_methods
from django.views.decorators.csrf import csrf_exempt
from django.utils.http import url_has_allowed_host_and_scheme
from django.utils import timezone
from django.urls import reverse

from .control_auth import CONTROL_SESSION
from .forms import MetaCredentialForm, PublishingTargetForm
from .models import AIMediaInsight, MediaAsset, MetaCredential, MetaCredentialEvent, PublishingTarget
from .services.ai import AIServiceError, ai_is_configured, get_or_generate_media_insight
from .services.cache import PUBLIC_MEDIA_SALT
from .services.credential_lifecycle import archive_credential_from_request, record_credential_event, restore_credential_from_request
from .services.drive import DriveConfigError, download_drive_file, get_drive_file_metadata, validate_target_drive_folder
from .services.health import build_target_health
from .services.media_transform import build_instagram_ready_image
from .services.meta import MetaAPIError, sync_credential_accounts
from .services.publishing import PublishingError, cancel_removed_slots, get_daily_slots, publish_due_targets, queue_manual_publish
from .services.proxy import unsign_media_token
from .services.telegram import send_daily_report


def _sync_status_message(prefix: str, result: dict[str, int]) -> str:
    return (
        f"{prefix} Existing settings preserved for {result['reused']} target(s); "
        f"{result['created']} new target(s) added; "
        f"{result.get('skipped', 0)} already-configured duplicate(s) skipped; "
        f"{result.get('missing', 0)} missing target(s) preserved."
    )


@require_http_methods(["GET", "POST"])
def login_view(request):
    if request.method == "POST":
        form = AuthenticationForm(request, data=request.POST)
        if form.is_valid():
            auth_login(request, form.get_user())
            request.session.pop(CONTROL_SESSION, None)
            next_url = request.POST.get("next") or request.GET.get("next")
            if url_has_allowed_host_and_scheme(next_url, {request.get_host()}, require_https=request.is_secure()):
                return redirect(next_url)
            return redirect("scheduler:dashboard")
        return render(request, "scheduler/login.html", {"form": form, "next": request.GET.get("next", "")})

    if request.user.is_authenticated:
        return redirect("scheduler:dashboard")
    form = AuthenticationForm(request)
    return render(request, "scheduler/login.html", {"form": form, "next": request.GET.get("next", "")})


def logout(request):
    auth_logout(request)
    return redirect("scheduler:login")


@require_http_methods(["GET", "POST"])
@login_required
def dashboard(request):
    return workspace_dashboard(request, request.user)


def workspace_dashboard(request, owner, *, control=False):
    dashboard_url = reverse("scheduler:control_workspace", args=[owner.pk]) if control else reverse("scheduler:dashboard")
    target_route = "scheduler:control_target" if control else "scheduler:target_detail"
    event_source = "workspace_control" if control else "dashboard"
    if request.method == "POST":
        action = request.POST.get("action")
        if action == "add_token":
            form = MetaCredentialForm(request.POST)
            if form.is_valid():
                credential = form.save(commit=False)
                credential.owner = owner
                credential.save()
                record_credential_event(
                    credential,
                    action=MetaCredentialEvent.ACTION_CREATED,
                    source=event_source,
                    actor=request.user.get_username() if control else request.META.get("REMOTE_ADDR", ""),
                    note="Credential saved from dashboard.",
                )
                try:
                    result = sync_credential_accounts(credential)
                    messages.success(
                        request,
                        _sync_status_message("Meta token saved and accounts synced.", result),
                    )
                except MetaAPIError as exc:
                    record_credential_event(
                        credential,
                        action=MetaCredentialEvent.ACTION_SYNC_FAILED,
                        source=event_source,
                        actor=request.user.get_username() if control else request.META.get("REMOTE_ADDR", ""),
                        note=str(exc),
                    )
                    messages.error(request, f"Token saved, but sync failed: {exc}")
                return redirect(dashboard_url)
        elif action == "sync_credential":
            credential = get_object_or_404(MetaCredential, pk=request.POST.get("credential_id"), owner=owner)
            if not credential.is_active:
                messages.error(request, f"{credential.label} is disabled. Re-enable the credential before syncing.")
                return redirect(dashboard_url)
            try:
                result = sync_credential_accounts(credential)
                messages.success(
                    request,
                    _sync_status_message(f"{credential.label} synced.", result),
                )
            except MetaAPIError as exc:
                messages.error(request, f"Sync failed: {exc}")
            return redirect(dashboard_url)
        elif action == "delete_credential":
            credential = get_object_or_404(MetaCredential, pk=request.POST.get("credential_id"), owner=owner)
            label = credential.label
            archive_credential_from_request(credential, request, source=event_source)
            messages.success(request, f"{label} archived. Existing accounts and targets were preserved.")
            return redirect(dashboard_url)
        elif action == "restore_credential":
            credential = get_object_or_404(MetaCredential, pk=request.POST.get("credential_id"), owner=owner)
            label = credential.label
            restore_credential_from_request(credential, request, source=event_source)
            messages.success(request, f"{label} restored. Sync accounts to refresh Meta assets.")
            return redirect(dashboard_url)
        elif action == "run_due_posts":
            if not control and not request.user.is_superuser:
                messages.error(request, "Only the admin can run this action.")
                return redirect(dashboard_url)
            result = publish_due_targets()
            messages.success(
                request,
                (
                    "Posting run completed. "
                    f"Checked={result['checked_targets']} Success={result['success']} "
                    f"Failed={result['failed']} Skipped={result['skipped']} "
                    f"Backoff={result['backoff']} Content exhausted={result['content_exhausted']} "
                    f"Misconfigured={result.get('misconfigured', 0)} Processed runs={result.get('processed_runs', 0)}"
                ),
            )
            return redirect(dashboard_url)
        elif action == "send_report":
            if not control and not request.user.is_superuser:
                messages.error(request, "Only the admin can run this action.")
                return redirect(dashboard_url)
            report = send_daily_report()
            messages.success(request, report["status_message"])
            return redirect(dashboard_url)
    form = MetaCredentialForm(request.POST if request.method == "POST" and request.POST.get("action") == "add_token" else None)

    targets = list(
        PublishingTarget.objects.filter(owner=owner).select_related("facebook_account", "instagram_account", "credential").annotate(
            ready_media_asset_count=Count("media_assets", filter=Q(media_assets__status="ready"))
        )
    )
    target_items = []
    for target in targets:
        health = build_target_health(target)
        target_items.append({"target": target, "health": health})

    active_scheduled_targets = [
        item
        for item in target_items
        if item["target"].is_active
        and item["target"].credential.is_active
        and item["target"].drive_folder_id
        and (item["target"].facebook_account_id or item["target"].instagram_account_id)
    ]
    context = {
        "form": form,
        "credentials": MetaCredential.objects.filter(owner=owner).prefetch_related("targets"),
        "control_workspace": owner if control else None,
        "target_route": target_route,
        "active_scheduled_targets": active_scheduled_targets,
        "connected_targets": [item for item in target_items if item["target"].is_connected_pair],
        "unconnected_targets": [item for item in target_items if not item["target"].is_connected_pair],
    }
    return render(request, "scheduler/dashboard.html", context)


@require_http_methods(["GET", "POST"])
@login_required
def target_detail(request, pk):
    target = get_object_or_404(
        PublishingTarget.objects.filter(owner=request.user).select_related("facebook_account", "instagram_account", "credential"),
        pk=pk,
    )
    return publishing_target_page(request, target)


def publishing_target_page(request, target, *, control=False):
    route = "scheduler:control_target" if control else "scheduler:target_detail"
    if request.method == "POST":
        action = request.POST.get("action", "save")
        if action == "test_post":
            try:
                queue_manual_publish(target)
            except PublishingError as exc:
                messages.error(request, str(exc))
            else:
                messages.success(request, "Post queued. The scheduler will publish it to the linked accounts. Refresh to check progress.")
            return redirect(route, pk=target.pk)
        if action == "generate_ai_insight":
            try:
                insight = get_or_generate_media_insight(target, force=True)
                messages.success(request, f"AI insight generated for {insight.drive_file_name}.")
            except AIServiceError as exc:
                messages.error(request, f"AI insight failed: {exc}")
            return redirect(route, pk=target.pk)
        if action == "apply_ai_caption":
            try:
                insight = get_or_generate_media_insight(target)
                if not insight.primary_caption.strip():
                    raise AIServiceError("AI did not return a usable caption.")
                target.default_caption = insight.primary_caption.strip()
                if insight.hashtags:
                    target.default_caption += "\n\n" + " ".join(insight.hashtags)
                target.save(update_fields=["default_caption", "updated_at"])
                messages.success(request, f"AI caption applied from {insight.drive_file_name}.")
            except AIServiceError as exc:
                messages.error(request, f"AI caption apply failed: {exc}")
            return redirect(route, pk=target.pk)
        form = PublishingTargetForm(request.POST, instance=target)
        old_slots = (target.posts_per_day, target.posting_times, target.posting_window_start, target.posting_window_end)
        if form.is_valid():
            with transaction.atomic():
                target = form.save(commit=False)
                new_slots = (target.posts_per_day, target.posting_times, target.posting_window_start, target.posting_window_end)
                if old_slots != new_slots:
                    PublishingTarget.objects.select_for_update().get(pk=target.pk)
                    one_time_slots = target.scheduled_runs.filter(
                        is_control_scheduled=True, scheduled_for__gt=timezone.now(),
                    ).values_list("scheduled_for", flat=True)
                    if any(slot in get_daily_slots(target, slot) for slot in one_time_slots):
                        form.add_error(None, "A one-time video already uses one of these times. Choose another recurring time.")
                if not form.errors:
                    target.save()
                    if old_slots != new_slots:
                        cancel_removed_slots(target)
            if not form.errors:
                messages.success(request, "Publishing target updated.")
                return redirect(route, pk=target.pk)
    else:
        form = PublishingTargetForm(instance=target)
    latest_ai_insight = target.ai_media_insights.order_by("-updated_at").first()
    ai_meta = {}
    if latest_ai_insight:
        ai_meta = (latest_ai_insight.raw_payload or {}).get("_ai_meta", {})
    context = {
        "target": target,
        "control_target": control,
        "form": form,
        "health": build_target_health(target),
        "ai_is_configured": ai_is_configured(),
        "latest_ai_insight": latest_ai_insight,
        "latest_ai_meta": ai_meta,
        "posting_timezone": settings.TIME_ZONE,
        "latest_manual_run": target.scheduled_runs.filter(is_manual=True, is_control_scheduled=False).order_by("-scheduled_for").first(),
    }
    return render(request, "scheduler/target_detail.html", context)


@csrf_exempt
@require_http_methods(["GET", "HEAD"])
def media_proxy(request, token, filename):
    try:
        payload = unsign_media_token(token)
    except (BadSignature, SignatureExpired):
        return HttpResponse("Invalid media token.", status=404)
    target = get_object_or_404(PublishingTarget, pk=payload["target_id"])
    if not target.is_active:
        return HttpResponse("Target inactive.", status=404)
    try:
        validate_target_drive_folder(target)
    except DriveConfigError:
        return HttpResponse(status=404)

    metadata = get_drive_file_metadata(payload["file_id"])
    variant = request.GET.get("variant", "")
    content_type = metadata.get("mimeType", "application/octet-stream")
    body = b""
    file_name = metadata.get("name", "media")

    should_transform_image = variant == "instagram_image" and content_type.startswith("image/")
    if should_transform_image or request.method != "HEAD":
        body = download_drive_file(payload["file_id"])
        if should_transform_image:
            body = build_instagram_ready_image(body)
            content_type = "image/jpeg"
            if "." in file_name:
                file_name = file_name.rsplit(".", 1)[0] + ".jpg"
            else:
                file_name += ".jpg"

    response = HttpResponse(body if request.method != "HEAD" else b"", content_type=content_type)
    response["Content-Disposition"] = f'inline; filename="{file_name}"'
    if body:
        response["Content-Length"] = str(len(body))
    elif metadata.get("size"):
        response["Content-Length"] = metadata["size"]
    return response


@require_http_methods(["GET", "HEAD"])
def public_media(request, public_key, filename):
    if settings.PUBLIC_MEDIA_REQUIRE_SIGNATURE:
        try:
            signed_key = TimestampSigner(salt=PUBLIC_MEDIA_SALT).unsign(
                request.GET.get("signature", ""), max_age=settings.PUBLIC_MEDIA_URL_MAX_AGE_SECONDS
            )
        except BadSignature:
            return HttpResponse("Media link is invalid or expired.", status=404)
        if signed_key != str(public_key):
            return HttpResponse("Media link is invalid or expired.", status=404)
    asset = get_object_or_404(MediaAsset.objects.select_related("target"), public_key=public_key, status=MediaAsset.STATUS_READY)
    if settings.GOOGLE_DRIVE_OWNER_FOLDERS:
        try:
            validate_target_drive_folder(asset.target)
        except DriveConfigError:
            return HttpResponse(status=404)
    path = Path(asset.local_path)
    if not path.exists():
        return HttpResponse("Cached media file missing.", status=404)
    # FileResponse closes the file handle when the response is sent.
    response = FileResponse(path.open("rb"), content_type=asset.content_type or "application/octet-stream")
    response["Content-Disposition"] = f'inline; filename="{asset.public_filename}"'
    response["Content-Length"] = str(asset.file_size)
    return response
