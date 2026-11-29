import fcntl
import json
import subprocess
import time
from typing import NamedTuple

from django.conf import settings
from django.core.management.base import BaseCommand
from django.db import close_old_connections

from ... import notes_policy, resources
from ...models import Job, Project
from ...operations import claim_job, finish_job, finish_notes_reconciliation

NOTES_RECHECK_INTERVAL = 5


class NotesResult(NamedTuple):
    status: str
    effective: dict | None
    error: str = ""


def apply_notes(project):
    status = Project.NotesStatus
    desired = notes_policy.requested_access(project)
    if not notes_policy.valid_policy(desired):
        return NotesResult(status.FAILED, None, "Review the vault folder paths and access levels.")
    archived = project.state == Project.State.ARCHIVED
    policy = notes_policy.no_access() if archived else desired
    command = ["/usr/bin/sudo", "-n", "--", settings.PROJECT_HELPER, "notes", project.slug, str(project.id)]
    failure = NotesResult(status.FAILED, None, "Could not confirm knowledge access. Check the host and retry this task.")
    try:
        result = subprocess.run(
            command, input=json.dumps(policy).encode("utf-8"), stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL, timeout=40, check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return failure
    if result.returncode == 0:
        if archived and notes_policy.grants_access(desired):
            return NotesResult(status.SUSPENDED, {})
        if notes_policy.grants_access(policy):
            return NotesResult(status.ACTIVE, policy)
        return NotesResult(status.INACTIVE, {})
    if result.returncode == 5:
        return NotesResult(
            status.FAILED, {}, "A selected vault folder is unavailable or unsafe. Review the folder paths.",
        )
    if result.returncode == 6:
        return NotesResult(status.SUSPENDED, {})
    return failure


def reconcile_notes():
    projects = Project.objects.exclude(notes_revision="").filter(
        state__in=[Project.State.READY, Project.State.ARCHIVED],
    ).exclude(notes_status__in=[Project.NotesStatus.INACTIVE, Project.NotesStatus.PENDING])
    for project in projects.iterator():
        if project.state == Project.State.ARCHIVED and project.notes_status == Project.NotesStatus.SUSPENDED:
            continue
        result = apply_notes(project)
        finish_notes_reconciliation(project, result.status, result.effective)


def perform(job):
    command = ["/usr/bin/sudo", "-n", "--", settings.PROJECT_HELPER]
    project = job.project
    if job.kind == Job.Kind.CLONE:
        return resources.clone_repository(job)
    if job.kind == Job.Kind.DIAGNOSTIC:
        return resources.run_diagnostic(job)
    if job.kind == Job.Kind.PREPARE:
        command.extend(["prepare", project.slug, str(project.id)])
        failure = "Could not prepare the workspace. Check the host setup and retry this task."
    else:
        command.extend(["clean-assets", project.slug, str(project.id), str(job.id), job.fingerprint])
        failure = "Could not clean assets. Check the host setup, then open Files to review the folder."
    try:
        result = subprocess.run(
            command, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            timeout=40, check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return failure
    if result.returncode == 0:
        return ""
    if result.returncode == 3 and job.kind == Job.Kind.CLEAN_ASSETS:
        return "Assets changed after review. Open Files and review the latest contents."
    if result.returncode == 4 and job.kind == Job.Kind.CLEAN_ASSETS:
        return "Project processes are still running. Stop them and retry the task."
    return failure


class Command(BaseCommand):
    help = "Run the project task worker."

    def add_arguments(self, parser):
        parser.add_argument("--once", action="store_true", help="Process at most one task.")

    def handle(self, *args, **options):
        with (settings.STATE_DIR / "worker.lock").open("a", encoding="ascii") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                self.stderr.write("The task worker is already running.")
                return
            next_recheck = 0
            while True:
                close_old_connections()
                job = claim_job()
                if job and job.kind == Job.Kind.NOTES:
                    result = apply_notes(job.project)
                    finish_job(job, result.error, notes_result=(result.status, result.effective))
                elif job:
                    finish_job(job, perform(job))
                resources.expire_grants()
                resources.reconcile_environment()
                if options["once"]:
                    return
                if time.monotonic() >= next_recheck:
                    reconcile_notes()
                    next_recheck = time.monotonic() + NOTES_RECHECK_INTERVAL
                if job is None:
                    time.sleep(1)
