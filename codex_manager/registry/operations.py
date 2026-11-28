from datetime import timedelta

from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from .models import Event, Job, Project

PENDING = (Job.State.QUEUED, Job.State.RUNNING)
LEASE = timedelta(seconds=90)


class OperationConflict(Exception):
    pass


def has_pending_jobs(project):
    return project.jobs.filter(state__in=PENDING).exists()


def _project_for(user, project_id):
    if not user.has_perm("registry.manage_projects"):
        raise Project.DoesNotExist
    return Project.objects.get(id=project_id, owner=user)


def _job_for(user, job_id):
    if not user.has_perm("registry.manage_projects"):
        raise Job.DoesNotExist
    return Job.objects.select_related("project").get(id=job_id, project__owner=user)


def _event(project, label, *, actor=None, job=None):
    Event.objects.create(project=project, label=label, actor=actor, job=job)


@transaction.atomic
def create_project(user, data):
    if not user.has_perm("registry.manage_projects"):
        raise Project.DoesNotExist
    project = Project.objects.filter(owner=user, request_key=data["idempotency_key"]).first()
    if project:
        return project
    if Project.objects.filter(slug=data["slug"]).exists():
        raise OperationConflict("This project path is already in use.")
    project = Project.objects.create(
        owner=user, request_key=data["idempotency_key"], name=data["name"], slug=data["slug"],
        github_repositories=data["github_repositories"], notes_folder=data["notes_folder"],
        notes_access=data["notes_access"],
    )
    job = Job.objects.create(project=project, requested_by=user, kind=Job.Kind.PREPARE)
    _event(project, "Project preparation queued", actor=user, job=job)
    return project


@transaction.atomic
def set_archived(user, project_id, archived):
    project = _project_for(user, project_id)
    target = Project.State.ARCHIVED if archived else Project.State.READY
    source = Project.State.READY if archived else Project.State.ARCHIVED
    if project.state == target:
        return
    if project.state != source or has_pending_jobs(project):
        raise OperationConflict("Wait for project setup and pending tasks to finish.")
    project.state = target
    project.archived_at = timezone.now() if archived else None
    project.save(update_fields=["state", "archived_at"])
    _event(project, "Project archived" if archived else "Project restored", actor=user)


@transaction.atomic
def queue_cleanup(user, project_id, fingerprint):
    project = _project_for(user, project_id)
    if project.state != Project.State.READY:
        raise OperationConflict("Only ready, active projects can clean assets.")
    existing = project.jobs.filter(kind=Job.Kind.CLEAN_ASSETS, fingerprint=fingerprint).first()
    if existing:
        return existing
    if has_pending_jobs(project):
        raise OperationConflict("Wait for the current task to finish before cleaning assets.")
    job = Job.objects.create(
        project=project, requested_by=user, kind=Job.Kind.CLEAN_ASSETS, fingerprint=fingerprint,
    )
    _event(project, "Asset cleanup queued", actor=user, job=job)
    return job


@transaction.atomic
def retry_job(user, job_id):
    job = _job_for(user, job_id)
    if job.is_pending:
        return
    if job.state != Job.State.FAILED:
        raise OperationConflict("This task cannot be retried.")
    preparing = job.kind == Job.Kind.PREPARE
    required_state = Project.State.FAILED if preparing else Project.State.READY
    if job.project.state != required_state or has_pending_jobs(job.project):
        raise OperationConflict("The project is not ready to retry this task.")
    job.state = Job.State.QUEUED
    job.error = ""
    job.save(update_fields=["state", "error", "updated_at"])
    if preparing:
        job.project.state = Project.State.PREPARING
        job.project.save(update_fields=["state"])
    _event(job.project, "Task queued again", actor=user, job=job)


@transaction.atomic
def claim_job():
    now = timezone.now()
    eligible = Q(state=Job.State.QUEUED) | Q(state=Job.State.RUNNING, lease_until__lte=now)
    job = Job.objects.filter(eligible).select_related("project").order_by("created_at").first()
    if job is None:
        return None
    recovered = job.state == Job.State.RUNNING
    job.state = Job.State.RUNNING
    job.attempts += 1
    job.lease_until = now + LEASE
    job.save(update_fields=["state", "attempts", "lease_until", "updated_at"])
    _event(job.project, "Task resumed after interruption" if recovered else "Task started", job=job)
    return job


@transaction.atomic
def finish_job(claim, error=""):
    job = Job.objects.select_related("project").get(pk=claim.pk)
    if job.state != Job.State.RUNNING or job.attempts != claim.attempts:
        return
    job.state = Job.State.FAILED if error else Job.State.COMPLETED
    job.error = error
    job.lease_until = None
    job.save(update_fields=["state", "error", "lease_until", "updated_at"])
    if job.kind == Job.Kind.PREPARE:
        job.project.state = Project.State.FAILED if error else Project.State.READY
        job.project.save(update_fields=["state"])
    _event(job.project, "Task failed" if error else "Task completed", job=job)
