import uuid

from django.conf import settings
from django.db import models


class Project(models.Model):
    class State(models.TextChoices):
        PREPARING = "preparing", "Preparing"
        READY = "ready", "Ready"
        FAILED = "failed", "Setup failed"
        ARCHIVED = "archived", "Archived"

    class NotesAccess(models.TextChoices):
        NONE = "none", "No access"
        READ = "read", "Read-only"
        WRITE = "write", "Read and write"

    class NotesStatus(models.TextChoices):
        INACTIVE = "inactive", "No access"
        PENDING = "pending", "Updating access"
        ACTIVE = "active", "Access active"
        SUSPENDED = "suspended", "Access paused"
        FAILED = "failed", "Access could not be confirmed"

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    owner = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT)
    request_key = models.UUIDField(editable=False)
    name = models.CharField(max_length=100)
    slug = models.SlugField(max_length=48, unique=True)
    state = models.CharField(max_length=12, choices=State, default=State.PREPARING)
    github_repositories = models.JSONField(default=list)
    agent_vm_creation = models.BooleanField(default=False)
    notes_folder = models.CharField(max_length=240, blank=True)
    notes_access = models.CharField(max_length=5, choices=NotesAccess, default=NotesAccess.NONE)
    notes_references = models.JSONField(default=list, blank=True)
    notes_full_vault = models.BooleanField(default=False)
    notes_revision = models.CharField(max_length=32, blank=True, default="")
    notes_applied_revision = models.CharField(max_length=32, blank=True, default="")
    notes_status = models.CharField(max_length=9, choices=NotesStatus, default=NotesStatus.INACTIVE)
    notes_effective = models.JSONField(default=dict, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    archived_at = models.DateTimeField(null=True)

    class Meta:
        ordering = ["name", "slug"]
        constraints = [
            models.UniqueConstraint(fields=["owner", "request_key"], name="unique_create_request"),
        ]
        permissions = [
            ("manage_projects", "Can use the project registry"),
            ("view_operations", "Can open registry diagnostics"),
        ]

    def __str__(self):
        return self.name


class Job(models.Model):
    class Kind(models.TextChoices):
        PREPARE = "prepare", "Prepare project"
        CLONE = "clone", "Clone GitHub repository"
        DIAGNOSTIC = "diagnostic", "Run secret diagnostic"
        CLEAN_ASSETS = "clean_assets", "Clean assets"
        NOTES = "notes", "Update knowledge access"

    class State(models.TextChoices):
        WAITING = "waiting", "Waiting for a secret"
        QUEUED = "queued", "Queued"
        RUNNING = "running", "In progress"
        COMPLETED = "completed", "Completed"
        FAILED = "failed", "Failed"

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    project = models.ForeignKey(Project, on_delete=models.PROTECT, related_name="jobs")
    requested_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT)
    kind = models.CharField(max_length=12, choices=Kind)
    state = models.CharField(max_length=12, choices=State, default=State.QUEUED)
    fingerprint = models.CharField(max_length=64, blank=True)
    attempts = models.PositiveIntegerField(default=0)
    lease_until = models.DateTimeField(null=True)
    error = models.CharField(max_length=240, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-created_at"]
        constraints = [
            models.UniqueConstraint(fields=["project", "kind", "fingerprint"], name="unique_project_job"),
        ]
        indexes = [models.Index(fields=["state", "lease_until"])]

    @property
    def is_pending(self):
        return self.state in {self.State.QUEUED, self.State.RUNNING}

    def __str__(self):
        return f"{self.project} — {self.get_kind_display()}"


class Event(models.Model):
    project = models.ForeignKey(Project, on_delete=models.PROTECT, related_name="events")
    job = models.ForeignKey(Job, null=True, on_delete=models.PROTECT, related_name="events")
    actor = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, on_delete=models.PROTECT)
    label = models.CharField(max_length=100)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["created_at", "id"]

    def __str__(self):
        return self.label


class RepositoryCheckout(models.Model):
    job = models.OneToOneField(Job, on_delete=models.PROTECT, related_name="checkout")
    repository_id = models.PositiveBigIntegerField()
    full_name = models.CharField(max_length=141)
    private = models.BooleanField()
    access_restored = models.BooleanField(default=False)


class TestEnvironment(models.Model):
    class State(models.TextChoices):
        PROVISIONING = "provisioning", "Creating"
        READY = "ready", "SSH verified"
        DELETING = "deleting", "Deleting"
        DELETED = "deleted", "Deleted"
        FAILED = "failed", "Needs attention"

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    project = models.ForeignKey(Project, on_delete=models.PROTECT, related_name="environments")
    state = models.CharField(max_length=12, choices=State, default=State.PROVISIONING)
    external_id = models.CharField(max_length=128, blank=True)
    ssh = models.JSONField(default=dict, blank=True)
    expires_at = models.DateTimeField()
    next_check_at = models.DateTimeField()
    error = models.CharField(max_length=240, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created_at"]
        constraints = [
            models.UniqueConstraint(
                fields=["project"], condition=~models.Q(state="deleted"),
                name="one_active_test_environment",
            ),
        ]


class SecretGrant(models.Model):
    class State(models.TextChoices):
        ACTIVE = "active", "Granted"
        REVOKED = "revoked", "Revoked"
        EXPIRED = "expired", "Expired"
        USED = "used", "Finished"

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    job = models.OneToOneField(Job, on_delete=models.PROTECT, related_name="secret_grant")
    environment = models.ForeignKey(TestEnvironment, null=True, on_delete=models.PROTECT)
    name = models.CharField(max_length=64)
    started_at = models.DateTimeField(null=True)
    state = models.CharField(max_length=8, choices=State, default=State.ACTIVE)
    expires_at = models.DateTimeField()
    created_at = models.DateTimeField(auto_now_add=True)


class BrowserSignIn(models.Model):
    class State(models.TextChoices):
        REQUESTED = "requested", "Your input is needed"
        VERIFIED = "verified", "Signed in · Ready to continue"
        SENDING = "sending", "Checking delivery"
        ACCEPTED = "accepted", "Continuation delivered"
        UNKNOWN = "unknown", "Delivery could not be confirmed"
        CANCELED = "canceled", "Canceled"

    id = models.UUIDField(primary_key=True, editable=False)
    project = models.ForeignKey(Project, on_delete=models.PROTECT, related_name="browser_sign_ins")
    generation = models.UUIDField(editable=False)
    thread_id = models.CharField(max_length=100)
    cwd = models.CharField(max_length=1024)
    checkpoint = models.CharField(max_length=100)
    state = models.CharField(max_length=12, choices=State, default=State.REQUESTED)
    turn_id = models.CharField(max_length=100, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-created_at"]


class FirstRunCode(models.Model):
    digest = models.CharField(max_length=64)
    expires_at = models.DateTimeField()
    used = models.BooleanField(default=False)
