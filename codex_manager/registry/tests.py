from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from uuid import uuid4

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission
from django.test import Client, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from . import notes_policy, obsidian_sync, operations
from .models import Event, Job, Project


@override_settings(
    SECURE_SSL_REDIRECT=False, ALLOWED_HOSTS=["testserver"],
    PASSWORD_HASHERS=["django.contrib.auth.hashers.MD5PasswordHasher"],
)
class RegistryTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        users = get_user_model().objects
        cls.owner = users.create_user("project-owner")
        cls.other = users.create_user("another-owner")
        cls.operator = users.create_user("diagnostics", is_staff=True)
        cls.staff = users.create_user("ordinary-staff", is_staff=True)
        permissions = Permission.objects.filter(content_type__app_label="registry")
        for owner in (cls.owner, cls.other):
            owner.user_permissions.add(permissions.get(codename="manage_projects"))
        cls.operator.user_permissions.add(
            *permissions.filter(codename__in=["view_operations", "view_project"]),
        )

    def setUp(self):
        self.client.force_login(self.owner)
        self.data = {
            "name": "Example project", "slug": "new", "idempotency_key": uuid4(),
            "github_repositories": "example-org/example-repo\nExample-Org/example-repo",
            "notes_folder": "Projects/Example", "notes_access": "read",
        }

    def create_project(self):
        response = self.client.post(reverse("project-new"), self.data)
        project = Project.objects.get(owner=self.owner)
        task = project.jobs.get()
        self.assertRedirects(response, reverse("task", args=[task.id]))
        return project, task

    def mark_ready(self):
        project, _ = self.create_project()
        operations.finish_job(operations.claim_job())
        project.refresh_from_db()
        return project

    def review_notes(self, project, **data):
        return self.client.post(reverse("project-notes", args=[project.slug]), {"action": "review", **data})

    def save_notes(self, project, review):
        return self.client.post(reverse("project-notes", args=[project.slug]), {"action": "save", "review": review})

    def test_notes_changes_require_owner_review_and_a_confirmed_task(self):
        self.assertContains(self.client.get(reverse("project-new")), "Knowledge access")
        project = self.mark_ready()
        url = reverse("project-notes", args=[project.slug])
        overview = self.client.get(reverse("project", args=[project.slug]))
        self.assertContains(overview, "Review knowledge access")
        editor = self.client.get(url)
        self.assertContains(editor, "<h1>Knowledge access</h1>")
        self.assertContains(editor, "No access")
        self.assertEqual(self.save_notes(project, "invalid").status_code, 409)
        invalid = self.review_notes(project, folder="../outside", access="write")
        self.assertContains(invalid, "Enter a valid folder path relative to the vault")
        reviewed = self.review_notes(
            project, folder="Projects/Example", access="write", references="Handbook", full_vault="on",
        )
        grant = reviewed.context["review"]
        self.assertContains(reviewed, "<h1>Review knowledge access</h1>")
        self.assertContains(reviewed, "references/Handbook/")
        self.client.force_login(self.other)
        self.assertEqual(self.save_notes(project, grant).status_code, 404)
        self.client.force_login(self.owner)
        submitted = self.save_notes(project, grant)
        self.assertEqual(submitted.status_code, 302)
        task = self.client.get(submitted.url)
        self.assertContains(task, "Update knowledge access")
        self.assertContains(task, "Knowledge access update queued")
        project.refresh_from_db()
        self.assertEqual(project.notes_status, Project.NotesStatus.PENDING)
        self.assertEqual(project.notes_effective, {})

        selected = notes_policy.requested_access(project)
        operations.finish_job(operations.claim_job(), notes_result=(Project.NotesStatus.ACTIVE, selected))
        self.assertEqual(self.save_notes(project, grant).status_code, 409)
        partial = self.review_notes(project, access="none", full_vault="on")
        self.assertContains(partial, "Full vault remains readable")
        self.assertEqual(self.save_notes(project, partial.context["review"]).status_code, 302)
        project.refresh_from_db()
        operations.finish_job(
            operations.claim_job(),
            notes_result=(Project.NotesStatus.ACTIVE, notes_policy.requested_access(project)),
        )
        self.assertContains(self.client.get(url), "Review full revocation")
        revoke = self.client.post(url, {"action": "revoke"})
        self.assertNotContains(revoke, "Full vault remains readable")
        self.assertEqual(self.save_notes(project, revoke.context["review"]).status_code, 302)
        operations.finish_job(operations.claim_job(), notes_result=(Project.NotesStatus.INACTIVE, {}))
        project.refresh_from_db()
        self.assertEqual(project.notes_status, Project.NotesStatus.INACTIVE)
        self.assertEqual(project.notes_applied_revision, project.notes_revision)
        self.assertEqual(project.notes_effective, {})

    def test_notes_review_expires_when_overlapping_write_access_changes(self):
        first = self.mark_ready()
        second = operations.create_project(self.other, {
            **self.data, "name": "Private second project", "slug": "second", "idempotency_key": uuid4(),
            "github_repositories": [],
        })
        operations.finish_job(operations.claim_job())
        stale = self.review_notes(first, folder="Projects/Example", access="write").context["review"]
        policy = {**notes_policy.no_access(), "folder": "Projects", "access": "write"}
        operations.queue_notes(self.other, second.id, policy, revision="", sharing=[])
        self.assertEqual(self.save_notes(first, stale).status_code, 409)
        current = self.review_notes(first, folder="Projects/Example", access="write")
        self.assertContains(current, "Another owner’s project")
        self.assertNotContains(current, "Private second project")

    def test_create_tracks_one_task_and_retains_source_selections(self):
        self.assertContains(self.client.get(reverse("project-new")), 'lang="en"')
        project, task = self.create_project()
        duplicate = self.client.post(reverse("project-new"), self.data)
        self.assertRedirects(duplicate, reverse("task", args=[task.id]))
        self.assertEqual(Project.objects.count(), 1)
        self.assertEqual(Job.objects.count(), 1)
        self.assertEqual(project.github_repositories, ["example-org/example-repo"])
        self.assertEqual(project.notes_folder, "Projects/Example")
        self.assertEqual(project.notes_access, "read")
        detail = self.client.get(reverse("project", args=[project.slug]))
        self.assertContains(detail, "Example project")
        self.assertContains(detail, "example-org/example-repo")

    def test_connections_show_only_a_recent_success_as_in_sync(self):
        with TemporaryDirectory() as temporary:
            runtime = Path(temporary) / "sync"
            with patch.object(obsidian_sync, "RUNTIME_DIRECTORY", runtime):
                url = reverse("connections")
                self.assertContains(self.client.get(url), "Disconnected")
                runtime.mkdir()
                self.assertContains(self.client.get(url), "Verification required")
                stamp = int(timezone.now().timestamp())
                obsidian_sync.publish_report(True, stamp)
                response = self.client.get(url)
                self.assertContains(response, "In sync")
                self.assertContains(response, "Last successful sync")
                obsidian_sync.publish_report(False, stamp)
                response = self.client.get(url)
                self.assertContains(response, "Verification required")
                self.assertNotContains(response, "In sync")

    def test_source_paths_are_validated(self):
        response = self.client.post(reverse("project-new"), {
            **self.data, "github_repositories": "https://example.org/owner/repo", "notes_folder": "../outside",
        })
        self.assertContains(response, "Enter each repository as owner/repository.")
        self.assertContains(response, "Enter a folder path relative to the vault.")
        self.assertFalse(Project.objects.exists())

    def test_archive_waits_for_tasks_and_is_reversible(self):
        project, _ = self.create_project()
        archive = reverse("project-archive", args=[project.slug])
        self.assertEqual(self.client.get(archive).status_code, 405)
        self.assertEqual(self.client.post(archive).status_code, 409)
        operations.finish_job(operations.claim_job())
        detail = reverse("project", args=[project.slug])
        self.assertRedirects(self.client.post(archive), detail)
        self.assertRedirects(self.client.post(archive), detail)
        self.assertEqual(Event.objects.filter(label="Project archived").count(), 1)
        self.assertNotContains(self.client.get(reverse("projects")), project.name)
        self.assertContains(self.client.get(reverse("projects"), {"tab": "archived"}), project.name)
        self.assertRedirects(self.client.post(reverse("project-restore", args=[project.slug])), detail)
        self.assertContains(self.client.get(reverse("projects")), project.name)

    def test_expired_claim_can_resume_but_cannot_finish_twice(self):
        project, task = self.create_project()
        first_claim = operations.claim_job()
        self.assertIsNone(operations.claim_job())
        Job.objects.filter(id=task.id).update(lease_until=timezone.now())
        second_claim = operations.claim_job()
        self.assertEqual(first_claim.id, second_claim.id)
        self.assertEqual(second_claim.attempts, 2)
        operations.finish_job(first_claim, "An old attempt failed.")
        project.refresh_from_db()
        self.assertEqual(project.state, Project.State.PREPARING)
        operations.finish_job(second_claim)
        project.refresh_from_db()
        self.assertEqual(project.state, Project.State.READY)
        self.assertEqual(Event.objects.filter(label="Task resumed after interruption").count(), 1)

    def test_owner_and_diagnostics_permissions(self):
        project, task = self.create_project()
        self.assertRedirects(
            self.client.get(reverse("admin:index")), "/admin/login/?next=/admin/",
            fetch_redirect_response=False,
        )
        self.client.force_login(self.other)
        for route, arg in (("project", project.slug), ("project-files", project.slug), ("task", task.id)):
            with self.subTest(route=route):
                self.assertEqual(self.client.get(reverse(route, args=[arg])).status_code, 404)
        self.assertEqual(self.client.post(reverse("project-archive", args=[project.slug])).status_code, 404)
        self.client.force_login(self.staff)
        self.assertEqual(self.client.get(reverse("admin:index")).status_code, 302)
        self.client.force_login(self.operator)
        self.assertContains(self.client.get(reverse("admin:index")), "Registry diagnostics")
        self.assertEqual(self.client.get(reverse("projects")).status_code, 403)
        admin_change = reverse("admin:registry_project_change", args=[project.id])
        self.assertEqual(self.client.get(admin_change).status_code, 200)
        self.assertEqual(self.client.post(admin_change, {"state": "archived"}).status_code, 403)

    def test_diagnostics_login_rejects_staff_without_permission(self):
        self.client.logout()
        self.staff.set_password("test-staff-password")
        self.staff.save(update_fields=["password"])
        response = self.client.post(reverse("admin:login"), {
            "username": self.staff.username,
            "password": "test-staff-password",
            "next": reverse("admin:index"),
        })
        self.assertContains(response, "staff account")
        self.assertNotIn("_auth_user_id", self.client.session)

    def test_writes_require_csrf_tokens(self):
        project = self.mark_ready()
        client = Client(enforce_csrf_checks=True)
        client.force_login(self.owner)
        response = client.get(reverse("project", args=[project.slug]))
        token = response.cookies["csrftoken"].value
        archive = reverse("project-archive", args=[project.slug])
        self.assertContains(client.post(archive), "Form expired", status_code=403)
        self.assertEqual(client.post(archive, {"csrfmiddlewaretoken": token}).status_code, 302)

    def test_files_reject_links_and_preserve_downloads_on_archive(self):
        project = self.mark_ready()
        with TemporaryDirectory() as directory, override_settings(PROJECTS_DIR=Path(directory)):
            base = Path(directory)
            repos = base / project.slug / "repos"
            repos.mkdir(parents=True)
            note = repos / "sample.txt"
            note.write_bytes(b"test content\n")
            (repos / "alias").symlink_to(note)
            (repos / "outside").symlink_to(base, target_is_directory=True)
            browse = reverse("project-files", args=[project.slug])
            download = reverse("project-download", args=[project.slug])
            self.assertContains(self.client.get(browse, {"path": "repos"}), "sample.txt")
            for path in ("repos/alias", "repos/outside/new/repos/sample.txt", "../new/repos/sample.txt"):
                with self.subTest(path=path):
                    self.assertEqual(self.client.get(download, {"path": path}).status_code, 404)
            self.client.post(reverse("project-archive", args=[project.slug]))
            response = self.client.get(download, {"path": "repos/sample.txt"})
            self.assertEqual(b"".join(response.streaming_content), b"test content\n")
            response.close()

    def test_cleanup_rejects_stale_preview_and_deduplicates_a_submission(self):
        project = self.mark_ready()
        with TemporaryDirectory() as directory, override_settings(PROJECTS_DIR=Path(directory)):
            assets = Path(directory) / project.slug / "assets"
            assets.mkdir(parents=True)
            artifact = assets / "temporary.txt"
            artifact.write_text("draft")
            url = reverse("project-assets", args=[project.slug])
            preview = self.client.get(url).context["fingerprint"]
            artifact.write_text("changed")
            self.assertContains(self.client.post(url, {"fingerprint": preview}), "Assets changed", status_code=409)
            fresh = self.client.get(url).context["fingerprint"]
            self.assertEqual(self.client.post(url, {"fingerprint": fresh}).status_code, 302)
            assets.rename(assets.with_name("detached"))
            self.assertEqual(self.client.post(url, {"fingerprint": fresh}).status_code, 302)
            self.assertEqual(project.jobs.filter(kind=Job.Kind.CLEAN_ASSETS).count(), 1)
