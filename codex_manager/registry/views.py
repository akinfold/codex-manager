import re
from uuid import uuid4

from django.contrib import messages
from django.contrib.auth.decorators import login_required, permission_required
from django.contrib.auth.views import LoginView, LogoutView
from django.db.models import OuterRef, Q, Subquery
from django.http import FileResponse, Http404, HttpResponseNotAllowed
from django.shortcuts import get_object_or_404, redirect, render
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_GET, require_POST, require_safe

from . import files, obsidian_sync, operations
from .forms import NewProjectForm
from .models import Job, Project


def project_access(view):
    return never_cache(login_required(permission_required("registry.manage_projects", raise_exception=True)(view)))


def _project(user, slug):
    return get_object_or_404(Project, owner=user, slug=slug)


def _job(user, job_id):
    return get_object_or_404(Job.objects.select_related("project"), project__owner=user, id=job_id)


def _can_browse(project):
    return project.state in {Project.State.READY, Project.State.ARCHIVED}


class RegistryLogin(LoginView):
    template_name = "registry/login.html"


class RegistryLogout(LogoutView):
    pass


@project_access
@require_safe
def projects(request):
    tab = "archived" if request.GET.get("tab") == "archived" else "active"
    query = request.GET.get("q", "").strip()[:100]
    owned = Project.objects.filter(owner=request.user)
    archived = owned.filter(state=Project.State.ARCHIVED)
    active = owned.exclude(state=Project.State.ARCHIVED)
    selected = archived if tab == "archived" else active
    if query:
        selected = selected.filter(Q(name__icontains=query) | Q(slug__icontains=query))
    latest = Job.objects.filter(project=OuterRef("pk")).order_by("-created_at").values("id")[:1]
    rows = list(selected.annotate(latest_id=Subquery(latest)))
    jobs = Job.objects.in_bulk({row.latest_id for row in rows if row.latest_id})
    for row in rows:
        row.latest_job = jobs.get(row.latest_id)
    return render(request, "registry/projects.html", {
        "tab": tab, "q": query, "projects": rows, "active_count": active.count(),
        "archived_count": archived.count(),
    })


@project_access
def new_project(request):
    if request.method == "POST":
        form = NewProjectForm(request.POST)
        if form.is_valid():
            try:
                project = operations.create_project(request.user, form.cleaned_data)
            except operations.OperationConflict as error:
                form.add_error("slug", str(error))
            else:
                job = project.jobs.get(kind=Job.Kind.PREPARE)
                return redirect("task", job.id)
    elif request.method in {"GET", "HEAD"}:
        form = NewProjectForm(initial={"idempotency_key": uuid4()})
    else:
        return HttpResponseNotAllowed(["GET", "HEAD", "POST"])
    return render(request, "registry/new.html", {"form": form})


@project_access
@require_safe
def project_detail(request, slug):
    project = _project(request.user, slug)
    return render(request, "registry/project.html", {
        "project": project,
        "jobs": project.jobs.all()[:15],
        "can_browse": _can_browse(project),
        "allow_archive": project.state == Project.State.READY and not operations.has_pending_jobs(project),
        "allow_restore": project.state == Project.State.ARCHIVED,
    })


def _set_archived(request, slug, archived):
    project = _project(request.user, slug)
    try:
        operations.set_archived(request.user, project.id, archived)
    except operations.OperationConflict as error:
        return _error(request, 409, "Project status changed", str(error))
    messages.success(request, "Project archived." if archived else "Project restored.")
    return redirect("project", project.slug)


@project_access
@require_POST
def archive_project(request, slug):
    return _set_archived(request, slug, True)


@project_access
@require_POST
def restore_project(request, slug):
    return _set_archived(request, slug, False)


@project_access
@require_safe
def project_files(request, slug):
    project = _project(request.user, slug)
    if not _can_browse(project):
        raise Http404
    path = request.GET.get("path", "")
    try:
        entries = files.list_entries(project, path)
    except (OSError, UnicodeError, ValueError) as error:
        raise Http404 from error
    return render(request, "registry/files.html", {
        "project": project, "entries": entries, "current_path": path,
        "parent_path": path.rpartition("/")[0] if path else None,
    })


@project_access
@require_safe
def download(request, slug):
    project = _project(request.user, slug)
    if not _can_browse(project):
        raise Http404
    try:
        stream, filename = files.open_download(project, request.GET.get("path", ""))
    except (OSError, UnicodeError, ValueError) as error:
        raise Http404 from error
    return FileResponse(stream, as_attachment=True, filename=filename)


@project_access
def assets(request, slug):
    project = _project(request.user, slug)
    if not _can_browse(project):
        raise Http404
    if request.method not in {"GET", "HEAD", "POST"}:
        return HttpResponseNotAllowed(["GET", "HEAD", "POST"])
    requested = request.POST.get("fingerprint", "")
    if request.method == "POST":
        if not re.fullmatch(r"[0-9a-f]{64}", requested):
            return bad_request(request, None)
        previous = project.jobs.filter(kind=Job.Kind.CLEAN_ASSETS, fingerprint=requested).first()
        if previous:
            return redirect("task", previous.id)
    try:
        names, fingerprint = files.asset_snapshot(project)
    except (OSError, UnicodeError, ValueError):
        return _error(request, 409, "Assets unavailable", "Open Files and check the asset folder.")
    if request.method == "POST":
        if requested != fingerprint or not names:
            return _error(request, 409, "Assets changed", "Review the asset folder again before cleaning up.")
        try:
            job = operations.queue_cleanup(request.user, project.id, requested)
        except operations.OperationConflict as error:
            return _error(request, 409, "Cleanup unavailable", str(error))
        return redirect("task", job.id)
    return render(request, "registry/assets.html", {
        "project": project, "asset_names": names, "fingerprint": fingerprint,
        "allow_cleanup": (
            bool(names) and project.state == Project.State.READY
            and not operations.has_pending_jobs(project)
        ),
    })


@project_access
@require_safe
def tasks(request):
    jobs = Job.objects.filter(project__owner=request.user).select_related("project")
    return render(request, "registry/tasks.html", {"jobs": jobs})


@project_access
@require_safe
def task(request, job_id):
    job = _job(request.user, job_id)
    return render(request, "registry/task.html", {
        "job": job, "events": job.events.all(),
        "can_retry": (
            job.state == Job.State.FAILED and job.project.state != Project.State.ARCHIVED
            and not operations.has_pending_jobs(job.project)
        ),
    })


@project_access
@require_POST
def retry_task(request, job_id):
    job = _job(request.user, job_id)
    try:
        operations.retry_job(request.user, job.id)
    except operations.OperationConflict as error:
        return _error(request, 409, "Retry unavailable", str(error))
    return redirect("task", job.id)


@project_access
@require_GET
def connections(request):
    return render(request, "registry/connections.html", {"obsidian": obsidian_sync.read_report()})


def _error(request, status, title, detail):
    response = render(request, "registry/error.html", {"title": title, "detail": detail}, status=status)
    response["Cache-Control"] = "no-store"
    return response


def bad_request(request, exception):
    return _error(request, 400, "Invalid request", "Return to the previous page and try again.")


def forbidden(request, exception):
    return _error(request, 403, "Access denied", "This account cannot open this page.")


def not_found(request, exception):
    return _error(request, 404, "Page unavailable", "Check the address or return to Projects.")


def server_error(request):
    return _error(request, 500, "Something went wrong", "Try again or check the service status.")


def csrf_error(request, reason=""):
    return _error(request, 403, "Form expired", "Open the form again before submitting it.")
