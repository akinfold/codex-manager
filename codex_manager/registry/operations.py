from datetime import timedelta
from uuid import uuid4

from django.db import transaction
from django.db.models import Case, Q, Value, When
from django.utils import timezone

from . import notes_policy
from .models import Event, Job, Project, RepositoryCheckout, TestEnvironment

PENDING = (Job.State.QUEUED, Job.State.RUNNING)
LEASE = timedelta(seconds=90)


class OperationConflict(Exception):
    pass


def has_pending_jobs(project):
    jobs = project.jobs.filter(state__in=PENDING)
    if project.state != Project.State.READY:
        jobs = jobs.exclude(kind=Job.Kind.CLONE)
    return jobs.exists()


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
        github_repositories=[repo["full_name"] for repo in data["github_repositories"]],
        notes_folder=data["notes_folder"],
        notes_access=data["notes_access"],
    )
    job = Job.objects.create(project=project, requested_by=user, kind=Job.Kind.PREPARE)
    _event(project, "Project preparation queued", actor=user, job=job)
    for repository in data["github_repositories"]:
        clone = Job.objects.create(
            project=project, requested_by=user, kind=Job.Kind.CLONE,
            fingerprint=str(repository["id"]),
        )
        RepositoryCheckout.objects.create(
            job=clone, repository_id=repository["id"], full_name=repository["full_name"],
            private=repository["private"],
        )
        _event(project, "Repository clone queued", actor=user, job=clone)
    return project


def notes_sharing(project, policy):
    if policy["access"] != Project.NotesAccess.WRITE:
        return []
    folder = policy["folder"].casefold()
    others = Project.objects.exclude(pk=project.pk).exclude(notes_revision="")
    names = []
    other_owner = False
    for other in others:
        selections = [other.notes_effective]
        if other.state == Project.State.READY:
            selections.append(notes_policy.requested_access(other))
        for selection in selections:
            if selection.get("access") != Project.NotesAccess.WRITE:
                continue
            selected = selection["folder"].casefold()
            if selected == folder or selected.startswith(folder + "/") or folder.startswith(selected + "/"):
                if other.owner_id == project.owner_id:
                    names.append(other.name)
                else:
                    other_owner = True
                break
    if other_owner:
        names.append("Another owner’s project")
    return sorted(names)


def _queue_notes(project, actor):
    project.notes_revision = uuid4().hex
    project.notes_status = Project.NotesStatus.PENDING
    project.save(update_fields=[
        "notes_folder", "notes_access", "notes_references", "notes_full_vault",
        "notes_revision", "notes_status",
    ])
    job = Job.objects.create(
        project=project, requested_by=actor, kind=Job.Kind.NOTES, fingerprint=project.notes_revision,
    )
    _event(project, "Knowledge access update queued", actor=actor, job=job)
    return job


@transaction.atomic
def queue_notes(user, project_id, policy, *, revision, sharing):
    project = _project_for(user, project_id)
    if not notes_policy.valid_policy(policy):
        raise OperationConflict("Review the vault folder paths and access levels.")
    if project.state != Project.State.READY or has_pending_jobs(project):
        raise OperationConflict("Wait until the project is ready and its current tasks are complete.")
    if revision != project.notes_revision or sharing != notes_sharing(project, policy):
        raise OperationConflict("Knowledge access changed. Review your choices again.")
    if (
        project.notes_revision and policy == notes_policy.requested_access(project)
        and project.notes_status != Project.NotesStatus.FAILED
    ):
        return None
    project.notes_folder = policy["folder"]
    project.notes_access = policy["access"]
    project.notes_references = policy["references"]
    project.notes_full_vault = policy["full_vault"]
    return _queue_notes(project, user)


@transaction.atomic
def set_archived(user, project_id, archived):
    project = _project_for(user, project_id)
    target = Project.State.ARCHIVED if archived else Project.State.READY
    source = Project.State.READY if archived else Project.State.ARCHIVED
    if project.state == target:
        return
    if project.state != source or has_pending_jobs(project):
        raise OperationConflict("Wait for project setup and pending tasks to finish.")
    if archived and project.environments.exclude(state=TestEnvironment.State.DELETED).exists():
        raise OperationConflict("Delete the test VM before archiving this project.")
    project.state = target
    project.archived_at = timezone.now() if archived else None
    project.save(update_fields=["state", "archived_at"])
    _event(project, "Project archived" if archived else "Project restored", actor=user)
    if project.notes_revision and (
        notes_policy.grants_access(notes_policy.requested_access(project))
        or project.notes_effective or project.notes_status == Project.NotesStatus.FAILED
    ):
        _queue_notes(project, user)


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


def can_retry_job(job):
    if job.state != Job.State.FAILED or job.kind == Job.Kind.DIAGNOSTIC:
        return False
    if job.kind == Job.Kind.CLONE:
        return job.project.state == Project.State.READY and (
            not job.error.startswith("GitHub access was denied.") or job.checkout.access_restored
        )
    if job.project.jobs.filter(state__in=PENDING).exclude(kind=Job.Kind.CLONE).exists():
        return False
    required_state = Project.State.FAILED if job.kind == Job.Kind.PREPARE else Project.State.READY
    if job.kind == Job.Kind.NOTES:
        return (
            job.project.state in (Project.State.READY, Project.State.ARCHIVED)
            and job.fingerprint == job.project.notes_revision
        )
    return job.project.state == required_state


@transaction.atomic
def retry_job(user, job_id):
    job = _job_for(user, job_id)
    if job.is_pending:
        return
    if not can_retry_job(job):
        raise OperationConflict("This task cannot be retried in its current state.")
    preparing = job.kind == Job.Kind.PREPARE
    if job.kind == Job.Kind.NOTES:
        job.project.notes_status = Project.NotesStatus.PENDING
        job.project.save(update_fields=["notes_status"])
    if job.kind == Job.Kind.CLONE:
        RepositoryCheckout.objects.filter(job=job).update(access_restored=False)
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
    priority = Case(When(kind=Job.Kind.NOTES, then=Value(0)), default=Value(1))
    eligible &= ~Q(kind=Job.Kind.CLONE) | Q(project__state=Project.State.READY)
    job = Job.objects.filter(eligible).select_related("project").order_by(priority, "created_at").first()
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
def finish_job(claim, error="", *, notes_result=None):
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
    if job.kind == Job.Kind.NOTES and job.fingerprint == job.project.notes_revision:
        _record_notes_result(job.project, *notes_result)
    _event(job.project, "Task failed" if error else "Task completed", job=job)


def _record_notes_result(project, status, effective):
    confirmed = status in (Project.NotesStatus.ACTIVE, Project.NotesStatus.INACTIVE)
    revision = project.notes_revision if confirmed else ""
    fields = {"notes_status": status, "notes_applied_revision": revision}
    if effective is not None:
        fields["notes_effective"] = effective
    changed = [name for name, value in fields.items() if getattr(project, name) != value]
    if changed:
        for name in changed:
            setattr(project, name, fields[name])
        project.save(update_fields=changed)
        _event(project, project.get_notes_status_display())


@transaction.atomic
def finish_notes_reconciliation(snapshot, status, effective):
    project = Project.objects.get(pk=snapshot.pk)
    if (
        project.state != snapshot.state or project.notes_revision != snapshot.notes_revision
        or project.notes_status == Project.NotesStatus.PENDING
    ):
        return
    _record_notes_result(project, status, effective)
