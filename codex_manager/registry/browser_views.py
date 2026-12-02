import os
from uuid import UUID

from django.contrib import messages
from django.db import transaction
from django.http import Http404
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.views.decorators.http import require_POST, require_safe

from codex_manager.browser import BrowserError, request

from .models import BrowserSignIn, Project
from .views import _project, project_access

OWNER_SOCKET = "/run/codex-manager-browser/owner.sock"
RESUME_SOCKET = "/run/codex-manager-browser-resume/resume.sock"
OUTCOMES = {
    "sign-in": "Sign-in could not be confirmed. Sign in on the site and try again.",
    "challenge": "The site requires a CAPTCHA. Take control to complete it in the browser.",
    "forbidden": "The site denied access. Check that the signed-in account has permission.",
    "network": "The site could not be reached. Try again when it is available.",
    "ambiguous": "The site returned an unexpected page. Take control to check access.",
    "unavailable": "The browser restarted or could not open. Browser access is paused.",
}


def configured():
    return os.environ.get("CODEX_MANAGER_BROWSER") == "1"


def browser(action="status", **params):
    if not configured():
        return {}
    try:
        return request(OWNER_SOCKET, action, **params)
    except BrowserError:
        return {}


def project_status(project):
    if project.state != Project.State.READY:
        return {}
    status = browser()
    return status if status.get("project") == project.slug else {}


def binding(status):
    return {key: status.get(key) for key in ("generation", "request_id")}


def current(event, status):
    return (
        status.get("request_id") == str(event.pk)
        and status.get("generation") == str(event.generation)
        and status.get("thread_id") == event.thread_id
        and status.get("cwd") == event.cwd
    )


def daemon(action, status, checkpoint=""):
    try:
        return request(
            RESUME_SOCKET, action, thread_id=status["thread_id"], cwd=status["cwd"],
            checkpoint=checkpoint, event_id=status["request_id"],
        )
    except BrowserError:
        return {"error": "unknown"}


@project_access
@require_safe
def overview(request, slug):
    project = _project(request.user, slug)
    status = project_status(project)
    history = project.browser_sign_ins.all()[:10]
    return render(request, "registry/browser.html", {
        "project": project, "browser": status, "history": history,
        "outcome": OUTCOMES.get(status.get("outcome"), ""),
    })


@project_access
@require_POST
def enable(request, slug):
    project = _project(request.user, slug)
    status = project_status(project)
    if status.get("state") in {"locked", "revoked"}:
        if project.browser_sign_ins.filter(state__in=["sending", "unknown"]).exists():
            messages.error(request, "Check delivery of the previous browser task before enabling access.")
            return redirect("project-browser", project.slug)
        enabled = browser("enable", generation=status["generation"])
        if enabled.get("state") != "ready":
            messages.error(request, "The browser could not be started.")
    return redirect("project-browser", project.slug)


@project_access
@require_POST
def pause(request, slug):
    project = _project(request.user, slug)
    status = project_status(project)
    if status.get("state") == "ready":
        if browser("pause", generation=status["generation"]).get("state") != "revoked":
            messages.error(request, "Browser access could not be paused.")
    return redirect("project-browser", slug)


@project_access
@require_POST
def claim(request, slug, request_id):
    project = _project(request.user, slug)
    status = project_status(project)
    if status.get("request_id") != str(request_id) or status.get("state") not in {"requested", "owner", "action"}:
        raise Http404
    event = project.browser_sign_ins.filter(pk=request_id).first()
    if event is None:
        result = daemon("checkpoint", status)
        if not result.get("turn_id"):
            messages.error(request, "Wait for the original Codex turn to finish, then take control.")
            return redirect("project-browser", slug)
        event, _ = BrowserSignIn.objects.get_or_create(
            pk=request_id, project=project, defaults={
                "generation": UUID(status["generation"]), "thread_id": status["thread_id"],
                "cwd": status["cwd"], "checkpoint": result["turn_id"],
            },
        )
    if current(event, status) and event.state == BrowserSignIn.State.REQUESTED:
        result = browser("takeover", **binding(status))
        if result.get("state") != "owner":
            messages.error(request, "The browser could not open for sign-in.")
    return redirect("browser-task", slug, event.pk)


def own_event(user, slug, request_id):
    project = _project(user, slug)
    return get_object_or_404(BrowserSignIn, project=project, pk=request_id)


@project_access
@require_safe
def task(request, slug, request_id):
    event = own_event(request.user, slug, request_id)
    status = project_status(event.project)
    active = current(event, status)
    return render(request, "registry/browser_task.html", {
        "event": event, "project": event.project,
        "browser": status if active else {},
        "outcome": OUTCOMES.get(status.get("outcome"), "") if active else "",
        "console_path": reverse("browser-task", args=[slug, event.pk]) + "console/",
    })


def update_sending(event, state, turn_id=""):
    BrowserSignIn.objects.filter(pk=event.pk, state=BrowserSignIn.State.SENDING).update(
        state=state, turn_id=turn_id,
    )


def deliver(event, status):
    state = BrowserSignIn.State
    if daemon("checkpoint", status).get("turn_id") != event.checkpoint:
        return "blocked"
    with transaction.atomic():
        claimed = BrowserSignIn.objects.filter(pk=event.pk, state=state.VERIFIED).update(state=state.SENDING)
    if not claimed:
        return ""
    released = browser("release", **binding(status))
    if released.get("state") != "ready":
        update_sending(event, state.REQUESTED)
        return ""
    result = daemon("continue", status, event.checkpoint)
    if result.get("turn_id"):
        update_sending(event, state.ACCEPTED, result["turn_id"])
        return ""
    if result.get("error") == "blocked" and browser("hold", **binding(status)).get("state") == "verified":
        update_sending(event, state.VERIFIED)
        return "blocked"
    browser("park", **binding(status))
    update_sending(event, state.UNKNOWN)
    return "unknown"


@project_access
@require_POST
def return_control(request, slug, request_id):
    event = own_event(request.user, slug, request_id)
    status = project_status(event.project)
    state = BrowserSignIn.State
    if current(event, status) and event.state == state.REQUESTED:
        verified = browser("verify", **binding(status))
        if verified.get("state") == "verified":
            BrowserSignIn.objects.filter(pk=event.pk, state=state.REQUESTED).update(state=state.VERIFIED)
        else:
            return redirect("browser-task", slug, event.pk)
    event.refresh_from_db()
    if current(event, status) and event.state == state.VERIFIED:
        result = deliver(event, status)
        if result == "blocked":
            messages.error(request, "Codex is busy or the task has changed. Check the original chat before continuing.")
    return redirect("browser-task", slug, event.pk)


@project_access
@require_POST
def cancel(request, slug, request_id):
    event = own_event(request.user, slug, request_id)
    status = project_status(event.project)
    state = BrowserSignIn.State
    canceled = BrowserSignIn.objects.filter(
        pk=event.pk, state__in=[state.REQUESTED, state.VERIFIED],
    ).update(state=state.CANCELED)
    if canceled and current(event, status):
        browser("cancel", **binding(status))
    return redirect("browser-task", slug, event.pk)


@project_access
@require_POST
def reconcile(request, slug, request_id):
    event = own_event(request.user, slug, request_id)
    state = BrowserSignIn.State
    if event.state in {state.SENDING, state.UNKNOWN}:
        result = daemon("reconcile", {
            "thread_id": event.thread_id, "cwd": event.cwd, "request_id": str(event.pk),
        })
        if result.get("turn_id"):
            BrowserSignIn.objects.filter(pk=event.pk, state__in=[state.SENDING, state.UNKNOWN]).update(
                state=state.ACCEPTED, turn_id=result["turn_id"],
            )
        else:
            messages.error(request, "Delivery could not be confirmed. Check the original chat and the site before acting again.")
    return redirect("browser-task", slug, event.pk)


def activity(user):
    status = browser()
    project = Project.objects.filter(owner=user, slug=status.get("project"), state=Project.State.READY).first()
    return {
        "browser_project": project,
        "browser_pending": project and status.get("state") in {"requested", "action", "owner"},
        "browser_tasks": BrowserSignIn.objects.filter(project__owner=user).select_related("project")[:15]
        if configured() else [],
    }
