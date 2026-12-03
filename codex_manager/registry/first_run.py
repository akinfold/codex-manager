import hashlib
import secrets
from datetime import timedelta

from django import forms
from django.contrib.auth import get_user_model
from django.contrib.auth.forms import UserCreationForm
from django.contrib.auth.models import Permission
from django.core.exceptions import ValidationError
from django.db import transaction
from django.http import Http404
from django.shortcuts import redirect, render
from django.utils import timezone
from django.views.decorators.cache import never_cache
from django.views.decorators.debug import sensitive_post_parameters
from django.views.decorators.http import require_http_methods

from .models import FirstRunCode


def issue_code():
    with transaction.atomic():
        if get_user_model().objects.exists() or FirstRunCode.objects.filter(pk=1, used=True).exists():
            raise ValidationError("The registry has already been initialized.")
        token = secrets.token_urlsafe(32)
        FirstRunCode.objects.update_or_create(pk=1, defaults={
            "digest": _digest(token),
            "expires_at": timezone.now() + timedelta(minutes=30),
        })
    return token


def _digest(token):
    return hashlib.sha256(token.encode()).hexdigest()


def _active_code():
    if get_user_model().objects.exists():
        return None
    return FirstRunCode.objects.filter(pk=1, used=False, expires_at__gt=timezone.now()).first()


class FirstRunForm(UserCreationForm):
    setup_code = forms.CharField(
        label="Setup code", min_length=43, max_length=43,
        widget=forms.PasswordInput(attrs={"autocomplete": "off"}),
    )
    field_order = ["setup_code", "username", "password1", "password2"]


@never_cache
@sensitive_post_parameters()
@require_http_methods(["GET", "HEAD", "POST"])
def setup(request):
    if not request.is_secure() or not _active_code():
        raise Http404
    form = FirstRunForm(request.POST if request.method == "POST" else None)
    if request.method == "POST" and form.is_valid():
        with transaction.atomic():
            code = _active_code()
            if code is None:
                raise Http404
            if secrets.compare_digest(_digest(form.cleaned_data["setup_code"]), code.digest):
                owner = form.save()
                owner.user_permissions.add(Permission.objects.get(
                    content_type__app_label="registry", codename="manage_projects",
                ))
                code.used = True
                code.digest = ""
                code.save(update_fields=["used", "digest"])
                return redirect("login")
        form.add_error("setup_code", "Enter the current setup code from the server.")
    return render(request, "registry/setup.html", {"form": form})
