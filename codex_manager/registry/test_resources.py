from contextlib import ExitStack
from datetime import timedelta
import os
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch
from uuid import uuid4

from cryptography.fernet import Fernet
from django.conf import settings
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from . import environment_agent, lab_provider, operations, resources
from .github_app import GithubApp, GithubPermissionError
from .models import Job, Project, SecretGrant, TestEnvironment


@override_settings(ALLOWED_HOSTS=["testserver"], SECURE_SSL_REDIRECT=False)
class ResourceTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        permission = Permission.objects.get(
            content_type__app_label="registry", codename="manage_projects",
        )
        owners = get_user_model().objects
        cls.owner = owners.create_user("owner")
        cls.other = owners.create_user("other-owner")
        cls.owner.user_permissions.add(permission)
        cls.other.user_permissions.add(permission)

    def setUp(self):
        self.client.force_login(self.owner)
        stack = self.enterContext(ExitStack())
        self.directory = Path(stack.enter_context(TemporaryDirectory()))
        (self.directory / "secrets").mkdir()
        key = self.directory / "secret-key"
        key.write_bytes(Fernet.generate_key())
        key.chmod(0o600)
        stack.enter_context(override_settings(STATE_DIR=self.directory))
        stack.enter_context(patch.dict(os.environ, {
            "CREDENTIALS_DIRECTORY": str(self.directory),
        }))

    def project(self, owner, slug):
        return Project.objects.create(
            owner=owner, slug=slug, name=slug, request_key=uuid4(), state=Project.State.READY,
        )

    def test_agent_can_only_use_its_own_vm_and_needs_creation_permission(self):
        first = self.project(self.owner, "first")
        second = self.project(self.other, "second")

        def project_account(uid):
            project = {1001: first, 1002: second}[uid]
            return SimpleNamespace(
                pw_name="cm-" + project.pk.hex[:24],
                pw_gecos=f"Codex Manager project {project.pk}",
                pw_dir=str(settings.PROJECTS_DIR / project.slug),
            )

        def invoke(uid, action):
            return environment_agent.dispatch(uid, {"action": action, "command": []})

        policy = reverse("environment-agent-policy", args=[first.slug])
        with patch.object(resources, "lab_installed", return_value=True), patch.object(
            environment_agent.pwd, "getpwuid", side_effect=project_account,
        ):
            with self.assertRaisesMessage(operations.OperationConflict, "disabled agent VM creation"):
                invoke(1001, "create")
            self.client.force_login(self.other)
            self.assertEqual(self.client.post(policy, {"allow": "yes"}).status_code, 404)
            self.client.force_login(self.owner)
            self.assertRedirects(self.client.post(policy, {"allow": "yes"}),
                                 reverse("project-environments", args=[first.slug]))
            original = invoke(1001, "create")
            self.assertEqual(invoke(1001, "create"), original)
            self.assertEqual(invoke(1002, "status"), {"state": "absent"})
            self.client.post(policy)
            self.assertEqual(invoke(1001, "status"), original)
            self.assertEqual(invoke(1002, "delete"), {"state": "absent"})
            self.assertEqual(invoke(1001, "delete")["state"], "deleting")
            self.assertEqual(first.environments.count(), 1)
            with self.assertRaisesMessage(operations.OperationConflict, "active project account"):
                invoke(1003, "status")

    def test_github_clone_jobs_use_installation_scope_and_retry_independently(self):
        app = GithubApp(10, 20, self.directory / "pem", self.directory)
        catalog = [
            {"id": 6, "full_name": "example/private", "private": True},
            {"id": 7, "full_name": "example/another", "private": True},
        ]
        denied = {6}
        token_payloads = []
        published = set()

        def request(method, path, token, payload=None):
            if method == "POST" and path == "/app/installations/20/access_tokens":
                token_payloads.append(payload)
                ids = payload.get("repository_ids", [])
                if denied.intersection(ids):
                    raise GithubPermissionError()
                return {"token": f"fixture_{ids[0]}" if ids else "fixture_metadata"}
            if path.startswith("/installation/repositories"):
                self.assertEqual(token, "fixture_metadata")
                return {"repositories": catalog}
            if path.startswith("/repositories/"):
                repo_id = int(path.rsplit("/", 1)[1])
                self.assertEqual(token, f"fixture_{repo_id}")
                return next(repo for repo in catalog if repo["id"] == repo_id)
            self.assertEqual((method, path), ("DELETE", "/installation/token"))
            return {}

        def stage(full_name, token, path, staging_root):
            self.assertEqual(path.parent, staging_root)
            self.assertNotIn(token, path.name)
            (path / ".git").mkdir(parents=True)
            (path / ".git" / "config").write_text(f"url = https://github.com/{full_name}.git\n")
            return path

        def publish(job, *, check_only=False):
            repo_id = job.checkout.repository_id
            if check_only:
                return repo_id in published
            path = self.directory / f"{job.project_id.hex}-{repo_id}"
            self.assertNotIn("fixture_", (path / ".git" / "config").read_text())
            published.add(repo_id)
            return True

        with patch.object(resources, "github_for", return_value=app), patch.object(
            app, "_jwt", return_value="fixture_jwt",
        ), patch.object(app, "_request", side_effect=request), patch(
            "codex_manager.registry.github_checkout.clone", side_effect=stage,
        ) as clone, patch.object(resources, "publish_checkout", side_effect=publish):
            new = reverse("project-new")
            self.assertContains(self.client.get(new), "example/private (private)")
            data = {
                "name": "Integration", "idempotency_key": uuid4(), "notes_access": "none",
                "github_repositories": ["6", "7", "6"],
            }
            self.assertEqual(self.client.post(new, data).status_code, 302)
            self.assertEqual(self.client.post(new, data).status_code, 302)
            setup = operations.claim_job()
            project = setup.project
            self.assertEqual(setup.kind, Job.Kind.PREPARE)
            self.assertIsNone(operations.claim_job())
            operations.finish_job(setup)
            for _ in range(2):
                job = operations.claim_job()
                operations.finish_job(job, resources.clone_repository(job))
            failed = project.jobs.get(checkout__repository_id=6)
            task = reverse("task", args=[failed.pk])
            retry = reverse("task-retry", args=[failed.pk])
            recheck = reverse("repository-recheck", args=[failed.pk])
            self.assertContains(self.client.get(task), "GitHub access was denied")
            self.assertNotContains(self.client.get(task), "Retry clone")
            self.assertEqual(self.client.post(retry).status_code, 409)
            self.assertEqual(published, {7})
            self.assertEqual(self.client.post(recheck).status_code, 302)
            failed.checkout.refresh_from_db()
            self.assertFalse(failed.checkout.access_restored)
            denied.clear()
            self.assertEqual(self.client.post(recheck).status_code, 302)
            self.assertContains(self.client.get(task), "Retry clone")
            self.assertEqual(self.client.post(retry).status_code, 302)
            job = operations.claim_job()
            self.assertEqual(job.pk, failed.pk)
            operations.finish_job(job, resources.clone_repository(job))
            self.assertEqual(published, {6, 7})
            self.assertEqual(clone.call_count, 2)
            self.assertEqual(project.jobs.get(checkout__repository_id=7).attempts, 1)
            self.assertIn({"permissions": {"metadata": "read", "contents": "read"},
                           "repository_ids": [6]}, token_payloads)

    def test_vm_retries_keep_one_broker_id_and_deletion_requires_confirmation(self):
        project = self.project(self.owner, "alpha")
        other_project = self.project(self.other, "beta")
        fixture = Path(__file__).resolve().parents[2] / "tests" / "lab-broker-fixture"
        command = (sys.executable, str(fixture), str(self.directory / "broker.sqlite3"))
        url = reverse("project-environments", args=[project.slug])
        create = reverse("environment-create", args=[project.slug])
        with patch.object(lab_provider, "COMMAND", command), patch.object(resources, "COMMAND", command):
            self.assertContains(self.client.get(url), "Create test VM")
            self.assertEqual(self.client.post(create).status_code, 302)
            self.assertEqual(self.client.post(create).status_code, 302)
            environment = project.environments.get()
            self.assertContains(self.client.get(url), "Creating")
            resources.reconcile_environment()
            environment.refresh_from_db()
            self.assertEqual(environment.state, TestEnvironment.State.READY)
            self.assertContains(self.client.get(url), "Verified SSH endpoint")
            external_id = environment.external_id
            TestEnvironment.objects.filter(pk=environment.pk).update(next_check_at=timezone.now())
            resources.reconcile_environment()
            environment.refresh_from_db()
            self.assertEqual(environment.external_id, external_id)
            foreign = reverse("environment-delete", args=[other_project.slug, environment.pk])
            self.assertEqual(self.client.post(foreign, {"confirm": "yes"}).status_code, 404)
            delete = reverse("environment-delete", args=[project.slug, environment.pk])
            self.assertEqual(self.client.post(delete).status_code, 302)
            environment.refresh_from_db()
            self.assertEqual(environment.state, TestEnvironment.State.READY)
            self.assertEqual(self.client.post(delete, {"confirm": "yes"}).status_code, 302)
            self.assertContains(self.client.get(url), "Deleting")
            self.assertNotContains(self.client.get(url), "Verified SSH endpoint")
            resources.reconcile_environment()
            self.assertContains(self.client.get(url), "Recently deleted")
            environment.refresh_from_db()
            self.assertEqual(environment.state, TestEnvironment.State.DELETED)
            self.assertEqual(environment.external_id, external_id)
            self.client.post(create)
            expired = project.environments.exclude(state=TestEnvironment.State.DELETED).get()
            TestEnvironment.objects.filter(pk=expired.pk).update(expires_at=timezone.now() - timedelta(seconds=1))
            resources.reconcile_environment()
            expired.refresh_from_db()
            self.assertEqual(expired.state, TestEnvironment.State.DELETED)

    def test_vm_diagnostic_uses_a_separate_account_and_pins_the_broker_host_key(self):
        project = self.project(self.owner, "alpha")
        environment = project.environments.create(
            state=TestEnvironment.State.READY,
            expires_at=timezone.now() + timedelta(minutes=5),
            next_check_at=timezone.now(),
            ssh={"host": "192.0.2.2", "port": 2222, "username": "tester", "host_key": "ssh-ed25519 fixture"},
        )
        job = resources.create_diagnostic(project, self.owner)
        grant = SecretGrant(job=job, environment=environment, name="TEST_API_TOKEN", expires_at=environment.expires_at)

        endpoint = resources._endpoint(grant, self.directory)
        self.assertEqual(endpoint.user, "codex-manager-diagnostic")
        self.assertEqual(endpoint.identity_file, str(self.directory / "diagnostic-ssh-key"))
        self.assertEqual(Path(endpoint.known_hosts_file).read_text(), "[192.0.2.2]:2222 ssh-ed25519 fixture\n")

        environment.ssh["username"] = endpoint.user
        with self.assertRaisesMessage(resources.SecretRuntimeError, "separate SSH account"):
            resources._endpoint(grant, self.directory)

    def test_secrets_require_https_and_explicit_project_task_and_target(self):
        project = self.project(self.owner, "alpha")
        other = self.project(self.other, "beta")
        job = resources.create_diagnostic(project, self.owner)
        foreign = resources.create_diagnostic(other, self.other)
        self.enterContext(patch.dict(os.environ, {"CODEX_MANAGER_SECRET_TEST_PROJECT_ID": str(project.pk)}))
        url = reverse("project-secrets", args=[project.slug])
        value = "synthetic-fixture-" + uuid4().hex
        data = {"task": job.pk, "name": "TEST_API_TOKEN", "value": value, "minutes": "1"}
        self.assertEqual(self.client.post(url, data).status_code, 403)
        for invalid in ({}, {"environment": str(uuid4())},
                        {"environment": resources.HOST_TARGET, "task": foreign.pk}):
            response = self.client.post(url, {**data, **invalid}, secure=True)
            self.assertContains(response, "form-errors")
            self.assertNotContains(response, value)
        self.assertFalse(SecretGrant.objects.exists())
        response = self.client.post(url, {**data, "environment": resources.HOST_TARGET}, secure=True)
        self.assertEqual(response.status_code, 302)
        grant = SecretGrant.objects.get(job=job)
        path = resources.secret_path(grant.pk)
        self.assertNotIn(value, path.read_text())
        self.assertNotContains(self.client.get(url, secure=True), value)
        self.client.force_login(self.other)
        revoke = reverse("secret-revoke", args=[project.slug, grant.pk])
        self.assertEqual(self.client.post(revoke, secure=True).status_code, 404)
        self.client.force_login(self.owner)
        with self.captureOnCommitCallbacks(execute=True):
            self.assertEqual(self.client.post(revoke, secure=True).status_code, 302)
        self.assertFalse(path.exists())
        job = operations.claim_job()
        self.assertEqual(resources.run_diagnostic(job), "The diagnostic secret was revoked or expired before delivery.")
