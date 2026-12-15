from functools import wraps
from hashlib import sha256

from django import forms
from django.conf import settings
from django.contrib.auth import authenticate, get_user_model
from django.core.cache import cache
from django.http import HttpResponseForbidden
from django.shortcuts import redirect
from django.utils import timezone
from django.views.decorators.cache import never_cache

from .services.locks import process_lock


CONTROL_GROUP = "Workspace control operators"
CONTROL_SESSION = "workspace_control_session"
CONTROL_SESSION_SECONDS = 12 * 60 * 60


def allowed_control_emails():
    return {value.strip().casefold() for value in settings.CONTROL_CENTER_ALLOWED_EMAILS if value.strip()}


def is_control_operator(user):
    return (
        user.is_authenticated and user.is_active
        and user.email.strip().casefold() in allowed_control_emails()
        and user.groups.filter(name=CONTROL_GROUP).exists()
    )


def has_control_session(request):
    session = request.session.get(CONTROL_SESSION)
    if not isinstance(session, dict) or session.get("user") != request.user.pk:
        return False
    until = session.get("until")
    return isinstance(until, int) and until > timezone.now().timestamp() and is_control_operator(request.user)


def control_required(view):
    @never_cache
    @wraps(view)
    def guarded(request, *args, **kwargs):
        if not has_control_session(request):
            if request.method == "GET":
                return redirect("scheduler:control_login")
            return HttpResponseForbidden("Sign in to Workspace Control before changing a workspace.")
        return view(request, *args, **kwargs)
    return guarded


class ControlLoginForm(forms.Form):
    email = forms.EmailField(widget=forms.EmailInput(attrs={"autocomplete": "username", "autocapitalize": "none"}))
    password = forms.CharField(strip=False, widget=forms.PasswordInput(attrs={"autocomplete": "current-password"}))

    def __init__(self, request, *args, **kwargs):
        self.request = request
        self.user = None
        super().__init__(*args, **kwargs)

    def clean(self):
        data = super().clean()
        if "email" not in data or "password" not in data:
            return data
        email = data["email"].strip().casefold()
        ip = self.request.META.get("REMOTE_ADDR", "")
        key = "control-login:" + sha256(ip.encode()).hexdigest()
        with process_lock(key) as acquired:
            if not acquired or cache.get(key, 0) >= 12:
                raise forms.ValidationError("Too many sign-in attempts. Try again in a few minutes.")
            candidates = list(get_user_model().objects.filter(email__iexact=email)[:2]) if email in allowed_control_emails() else []
            account = candidates[0] if len(candidates) == 1 else None
            if account is not None and not is_control_operator(account):
                account = None
            user = authenticate(
                self.request, username=account.get_username() if account else "!workspace-control-invalid!",
                password=data["password"],
            )
            if account is None or user is None or user.pk != account.pk:
                cache.set(key, cache.get(key, 0) + 1, timeout=15 * 60)
                raise forms.ValidationError("Sign-in failed. Check your email and Social Poster password.")
            cache.delete(key)
            self.user = user
        return data
