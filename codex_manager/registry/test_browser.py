from unittest.mock import patch
from uuid import uuid4

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission
from django.test import TestCase, override_settings
from django.urls import reverse

from .models import BrowserSignIn, Project


@override_settings(
    SECURE_SSL_REDIRECT=False, ALLOWED_HOSTS=["testserver"],
    PASSWORD_HASHERS=["django.contrib.auth.hashers.MD5PasswordHasher"],
)
class BrowserHandoffTests(TestCase):
    def setUp(self):
        accounts = get_user_model().objects
        self.owner = accounts.create_user("project-owner")
        self.other = accounts.create_user("other-owner")
        permission = Permission.objects.get(content_type__app_label="registry", codename="manage_projects")
        for user in (self.owner, self.other):
            user.user_permissions.add(permission)
        self.client.force_login(self.owner)
        self.project = Project.objects.create(
            owner=self.owner, name="Sample project", slug="sample",
            state=Project.State.READY, request_key=uuid4(),
        )
        self.request_id = uuid4()
        self.generation = uuid4()
        self.status = {
            "state": "requested", "project": self.project.slug, "request_id": str(self.request_id),
            "generation": str(self.generation), "thread_id": "sample-thread", "cwd": "/srv/sample",
        }

    def url(self, name):
        return reverse(name, args=[self.project.slug, self.request_id])

    def event(self, state=BrowserSignIn.State.REQUESTED):
        return BrowserSignIn.objects.create(
            pk=self.request_id, project=self.project, generation=self.generation,
            thread_id=self.status["thread_id"], cwd=self.status["cwd"], checkpoint="parked-turn",
            state=state,
        )

    @patch("codex_manager.registry.browser_views.browser")
    @patch("codex_manager.registry.browser_views.daemon", return_value={"error": "blocked"})
    def test_owner_can_take_control_only_after_the_original_turn_finishes(self, daemon, browser):
        browser.return_value = self.status
        claim = self.url("browser-claim")
        self.client.force_login(self.other)
        self.assertEqual(self.client.post(claim).status_code, 404)
        daemon.assert_not_called()
        self.client.force_login(self.owner)
        self.assertEqual(self.client.post(claim).status_code, 302)
        self.assertFalse(BrowserSignIn.objects.exists())
        daemon.return_value = {"turn_id": "parked-turn"}
        browser.side_effect = [self.status, {**self.status, "state": "owner"}]
        response = self.client.post(claim)
        self.assertRedirects(response, self.url("browser-task"), fetch_redirect_response=False)
        self.assertEqual(BrowserSignIn.objects.get().checkpoint, "parked-turn")

    @patch("codex_manager.registry.browser_views.browser")
    @patch("codex_manager.registry.browser_views.daemon")
    def test_unconfirmed_sign_in_stays_paused(self, daemon, browser):
        event = self.event()
        browser.side_effect = [
            {**self.status, "state": "owner"}, {**self.status, "state": "action", "outcome": "sign-in"},
        ]
        self.assertEqual(self.client.post(self.url("browser-return")).status_code, 302)
        event.refresh_from_db()
        self.assertEqual(event.state, BrowserSignIn.State.REQUESTED)
        daemon.assert_not_called()

    @patch("codex_manager.registry.browser_views.browser")
    @patch("codex_manager.registry.browser_views.daemon")
    def test_return_control_delivers_a_request_once(self, daemon, browser):
        event = self.event()
        browser.side_effect = [
            {**self.status, "state": "owner"}, {**self.status, "state": "verified"},
            {**self.status, "state": "ready"}, {**self.status, "state": "ready"},
        ]
        daemon.side_effect = [{"turn_id": "parked-turn"}, {"turn_id": "new-turn"}]
        for _ in range(2):
            self.assertEqual(self.client.post(self.url("browser-return")).status_code, 302)
        event.refresh_from_db()
        self.assertEqual((event.state, event.turn_id), (BrowserSignIn.State.ACCEPTED, "new-turn"))
        self.assertEqual([call.args[0] for call in daemon.call_args_list], ["checkpoint", "continue"])

    @patch("codex_manager.registry.browser_views.browser")
    @patch("codex_manager.registry.browser_views.daemon")
    def test_unknown_delivery_is_checked_in_history_and_never_resent(self, daemon, browser):
        event = self.event(BrowserSignIn.State.VERIFIED)
        browser.side_effect = [
            {**self.status, "state": "verified"}, {**self.status, "state": "ready"},
            {**self.status, "state": "revoked"}, {**self.status, "state": "revoked"},
        ]
        daemon.side_effect = [
            {"turn_id": "parked-turn"}, {"error": "unknown"}, {"turn_id": "new-turn"},
        ]
        self.client.post(self.url("browser-return"))
        event.refresh_from_db()
        self.assertEqual(event.state, BrowserSignIn.State.UNKNOWN)
        self.client.post(self.url("browser-return"))
        self.client.post(self.url("browser-reconcile"))
        event.refresh_from_db()
        self.assertEqual((event.state, event.turn_id), (BrowserSignIn.State.ACCEPTED, "new-turn"))
        self.assertEqual([call.args[0] for call in daemon.call_args_list],
                         ["checkpoint", "continue", "reconcile"])
