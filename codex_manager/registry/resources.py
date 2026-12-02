import os
from dataclasses import asdict
from datetime import timedelta
from pathlib import Path
import stat
import subprocess
from tempfile import TemporaryDirectory

from django.conf import settings
from django.db import transaction
from django.utils import timezone

from .github_app import GithubApp, GithubConfigurationError, GithubError, GithubPermissionError
from .lab_provider import COMMAND, LabProvider, LabProviderError
from .models import Job, Project, SecretGrant, TestEnvironment
from .operations import OperationConflict, _event
from .secret_runtime import SecretCipher, SecretRuntimeError, SecretScope, SSHEndpoint, run_ssh_diagnostic

VM_LIFETIME = timedelta(hours=1)
RECHECK = timedelta(seconds=10)
HOST_TARGET = "test-host"
DIAGNOSTIC_DURATION = 20
DIAGNOSTIC_USER = "codex-manager-diagnostic"


def github_for(user_id):
    if str(user_id) != os.environ.get("CODEX_MANAGER_GITHUB_OWNER_ID"):
        raise GithubConfigurationError()
    return GithubApp.from_environment()


def check_github(user):
    try:
        return github_for(user.pk).repositories(), ""
    except GithubError as exc:
        return [], exc.public_message


def publish_checkout(job, *, check_only=False):
    command = [
        "/usr/bin/sudo", "-n", "--", settings.PROJECT_HELPER,
        "check-checkout" if check_only else "publish-checkout",
        job.project.slug, str(job.project_id), str(job.checkout.repository_id),
    ]
    result = subprocess.run(
        command, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL, timeout=50, check=False,
    )
    return result.returncode == 0


def clone_repository(job):
    try:
        app = github_for(job.project.owner_id)
        if publish_checkout(job, check_only=True):
            return ""
        staging = app.staging_root / f"{job.project_id.hex}-{job.checkout.repository_id}"
        if staging.exists():
            with app.installation_token(job.checkout.repository_id):
                pass
        else:
            app.clone(job.checkout.repository_id, staging)
        if publish_checkout(job):
            return ""
    except GithubError as exc:
        return exc.public_message
    except (OSError, subprocess.SubprocessError):
        pass
    return "The checkout could not be published safely. Check the workspace and retry the clone."


def recheck_repository(job, user):
    if job.kind != Job.Kind.CLONE or job.state != Job.State.FAILED or job.project.owner_id != user.pk:
        raise OperationConflict("This checkout is not waiting for an access check.")
    try:
        with github_for(user.pk).installation_token(job.checkout.repository_id):
            pass
    except GithubPermissionError:
        job.checkout.access_restored = False
        job.checkout.save(update_fields=["access_restored"])
        raise
    job.checkout.access_restored = True
    job.checkout.save(update_fields=["access_restored"])
    _event(job.project, "Repository access restored", actor=user, job=job)


def lab_installed():
    return os.access(COMMAND[0], os.X_OK)


@transaction.atomic
def queue_environment(project, *, agent=False):
    project = Project.objects.get(pk=project.pk)
    if project.state != Project.State.READY:
        raise OperationConflict("Wait until the project is ready.")
    if agent and not project.agent_vm_creation:
        raise OperationConflict("The project owner has disabled agent VM creation.")
    if not lab_installed():
        raise OperationConflict("The test VM broker is unavailable on this host.")
    active = project.environments.exclude(state=TestEnvironment.State.DELETED).first()
    if active:
        return active
    now = timezone.now()
    environment = TestEnvironment.objects.create(
        project=project, expires_at=now + VM_LIFETIME, next_check_at=now,
    )
    _event(project, "Test VM requested")
    return environment


@transaction.atomic
def request_deletion(environment):
    environment = TestEnvironment.objects.get(pk=environment.pk)
    if environment.state in (TestEnvironment.State.DELETING, TestEnvironment.State.DELETED):
        return
    environment.state = TestEnvironment.State.DELETING
    environment.ssh = {}
    environment.next_check_at = timezone.now()
    environment.save(update_fields=["state", "ssh", "next_check_at"])
    for grant in SecretGrant.objects.filter(environment=environment, state=SecretGrant.State.ACTIVE):
        clear_grant(grant.pk, SecretGrant.State.REVOKED)
    _event(environment.project, "Test VM deletion requested")


def reconcile_environment():
    now = timezone.now()
    for expired in TestEnvironment.objects.filter(expires_at__lte=now).exclude(
        state__in=[TestEnvironment.State.DELETED, TestEnvironment.State.DELETING],
    ):
        request_deletion(expired)
    target = TestEnvironment.objects.filter(next_check_at__lte=timezone.now()).exclude(
        state=TestEnvironment.State.DELETED,
    ).order_by("next_check_at").first()
    if not target:
        return
    broker = LabProvider()
    identity = (target.project_id, target.pk)
    try:
        observed = broker.reconcile(*identity, external_id=target.external_id or None)
        TestEnvironment.objects.filter(pk=target.pk, external_id="").update(external_id=observed.external_id)
        if target.state == TestEnvironment.State.DELETING and observed.state != "deleted":
            observed = broker.delete(*identity, observed.external_id)
        elif observed.state == "absent" and target.state == TestEnvironment.State.PROVISIONING:
            if timezone.now() < target.expires_at and TestEnvironment.objects.filter(
                pk=target.pk, state=target.state,
            ).exists():
                observed = broker.create(*identity, target.expires_at, external_id=observed.external_id)
        if observed.state == "absent":
            state = target.state if target.state == TestEnvironment.State.PROVISIONING else TestEnvironment.State.FAILED
        else:
            state = observed.state
        ssh = asdict(observed.ssh) if observed.ssh else {}
        error = "The VM broker reported a provisioning failure." if state == TestEnvironment.State.FAILED else ""
    except LabProviderError:
        state = target.state
        ssh = {}
        error = "The VM broker could not verify this request. The worker will check again."
    TestEnvironment.objects.filter(pk=target.pk, state=target.state).update(
        state=state, ssh=ssh, error=error, next_check_at=timezone.now() + RECHECK,
    )


def cipher():
    credentials = os.environ.get("CREDENTIALS_DIRECTORY")
    if not credentials:
        raise SecretRuntimeError("Secret encryption key is unavailable.")
    return SecretCipher.from_credential(Path(credentials) / "secret-key")


def host_configured(project_id):
    return str(project_id) == os.environ.get("CODEX_MANAGER_SECRET_TEST_PROJECT_ID")


def secret_configured():
    credentials = os.environ.get("CREDENTIALS_DIRECTORY")
    return bool(credentials and os.access(Path(credentials) / "secret-key", os.R_OK))


@transaction.atomic
def create_diagnostic(project, actor):
    project = Project.objects.get(pk=project.pk)
    if project.state != Project.State.READY:
        raise OperationConflict("Wait until the project is ready.")
    if not secret_configured():
        raise OperationConflict("Secret storage is unavailable.")
    existing = project.jobs.filter(kind=Job.Kind.DIAGNOSTIC, state=Job.State.WAITING).first()
    if existing:
        return existing
    job = Job.objects.create(
        project=project, requested_by=actor, kind=Job.Kind.DIAGNOSTIC,
        state=Job.State.WAITING, fingerprint=os.urandom(16).hex(),
    )
    _event(project, "Diagnostic is waiting for a secret", actor=actor, job=job)
    return job


def secret_scope(grant, project_id):
    return SecretScope(
        str(project_id), str(grant.job_id), str(grant.environment_id or HOST_TARGET),
        grant.name, int(grant.expires_at.timestamp()),
    )


def secret_path(grant_id):
    return settings.STATE_DIR / "secrets" / grant_id.hex


def store_grant(project, actor, data):
    path = None
    wrote_file = False
    try:
        with transaction.atomic():
            job = project.jobs.filter(
                id=data["task"].pk, kind=Job.Kind.DIAGNOSTIC, state=Job.State.WAITING,
                project__state=Project.State.READY,
            ).first()
            if not job:
                raise OperationConflict("Choose a diagnostic task waiting for a secret in this project.")
            expires = timezone.now().replace(microsecond=0) + timedelta(minutes=data["minutes"])
            target = data["environment"]
            environment = None
            if target == HOST_TARGET:
                if not host_configured(project.pk):
                    raise OperationConflict("This test host is unavailable.")
            else:
                environment = project.environments.filter(
                    pk=target, state=TestEnvironment.State.READY, expires_at__gte=expires,
                ).exclude(ssh={}).first()
                if not environment:
                    raise OperationConflict("Choose a verified VM that will remain available until expiry.")
            grant = SecretGrant(job=job, environment=environment, name=data["name"], expires_at=expires)
            encrypted = cipher().encrypt(data["value"].encode("utf-8"), secret_scope(grant, project.pk))
            path = secret_path(grant.pk)
            with path.open("x", encoding="ascii") as stream:
                wrote_file = True
                os.fchmod(stream.fileno(), 0o640)
                stream.write(encrypted)
                stream.flush()
                os.fsync(stream.fileno())
            grant.save(force_insert=True)
            job.state = Job.State.QUEUED
            job.save(update_fields=["state", "updated_at"])
            _event(project, "Diagnostic secret granted", actor=actor, job=job)
            return grant
    except Exception:
        if wrote_file:
            path.unlink(missing_ok=True)
        raise


def clear_grant(grant_id, state):
    SecretGrant.objects.filter(pk=grant_id, state=SecretGrant.State.ACTIVE).update(state=state)
    transaction.on_commit(lambda: secret_path(grant_id).unlink(missing_ok=True), robust=True)


def expire_grants():
    for grant in SecretGrant.objects.filter(
        expires_at__lte=timezone.now(), state=SecretGrant.State.ACTIVE,
    ).values_list("pk", flat=True):
        clear_grant(grant, SecretGrant.State.EXPIRED)


def _authorized(grant):
    now = timezone.now()
    valid = SecretGrant.objects.filter(
        pk=grant.pk, state=SecretGrant.State.ACTIVE, expires_at__gt=now,
        job__state=Job.State.RUNNING, job__project__state=Project.State.READY,
    )
    if grant.environment_id:
        valid = valid.filter(
            environment__project_id=grant.job.project_id, environment__state=TestEnvironment.State.READY,
            environment__expires_at__gt=now,
        ).exclude(environment__ssh={})
    elif not host_configured(grant.job.project_id):
        return False
    return valid.exists()


def _endpoint(grant, directory):
    credentials = Path(os.environ["CREDENTIALS_DIRECTORY"])
    key = str(credentials / "diagnostic-ssh-key")
    if grant.environment_id:
        ssh = grant.environment.ssh
        if ssh["username"] == DIAGNOSTIC_USER:
            raise SecretRuntimeError("The diagnostic target requires a separate SSH account.")
        host = ssh["host"]
        port = ssh["port"]
        known_hosts = Path(directory) / "known_hosts"
        address = f"[{host}]:{port}" if port != 22 else host
        known_hosts.write_text(f"{address} {ssh['host_key']}\n", encoding="ascii")
        return SSHEndpoint(host, DIAGNOSTIC_USER, key, str(known_hosts), port)
    if host_configured(grant.job.project_id):
        return SSHEndpoint(
            "127.0.0.1", DIAGNOSTIC_USER, key, str(credentials / "diagnostic-known-hosts"),
        )
    raise SecretRuntimeError("Diagnostic target is unavailable.")


def run_diagnostic(job):
    grant = SecretGrant.objects.select_related("job", "environment").filter(job=job).first()
    if not grant:
        return "This diagnostic has no secret grant."
    if not _authorized(grant):
        state = SecretGrant.State.EXPIRED if grant.expires_at <= timezone.now() else SecretGrant.State.REVOKED
        clear_grant(grant.pk, state)
        return "The diagnostic secret was revoked or expired before delivery."
    if not SecretGrant.objects.filter(pk=grant.pk, started_at=None).update(started_at=timezone.now()):
        clear_grant(grant.pk, SecretGrant.State.USED)
        return "The diagnostic was interrupted. Create a new task to grant a fresh secret."
    try:
        fd = os.open(secret_path(grant.pk), os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, encoding="ascii") as stream:
            info = os.fstat(stream.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_mode & 0o007:
                raise SecretRuntimeError("Encrypted secret object is unavailable.")
            encrypted = stream.read(16384)
        with TemporaryDirectory() as directory:
            result = run_ssh_diagnostic(
                cipher(), encrypted, secret_scope(grant, job.project_id), _endpoint(grant, directory),
                authorized=lambda: _authorized(grant), duration=DIAGNOSTIC_DURATION,
            )
    except (KeyError, OSError, SecretRuntimeError, ValueError):
        clear_grant(grant.pk, SecretGrant.State.USED)
        return "Secret delivery could not be verified."
    if result.state == "expired":
        clear_grant(grant.pk, SecretGrant.State.EXPIRED)
        return "The diagnostic stopped when its secret expired."
    if result.state == "revoked":
        clear_grant(grant.pk, SecretGrant.State.REVOKED)
        return "The diagnostic stopped after its secret was revoked."
    clear_grant(grant.pk, SecretGrant.State.USED)
    return "" if result.state == "completed" else "The diagnostic could not reach the verified SSH target."
