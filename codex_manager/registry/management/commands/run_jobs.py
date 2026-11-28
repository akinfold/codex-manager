import fcntl
import subprocess
import time

from django.conf import settings
from django.core.management.base import BaseCommand
from django.db import close_old_connections

from ...models import Job
from ...operations import claim_job, finish_job


def perform(job):
    command = ["/usr/bin/sudo", "-n", "--", settings.PROJECT_HELPER]
    project = job.project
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
            while True:
                close_old_connections()
                job = claim_job()
                if job:
                    finish_job(job, perform(job))
                if options["once"]:
                    return
                if job is None:
                    time.sleep(1)
