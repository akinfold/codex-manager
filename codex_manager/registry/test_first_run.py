from datetime import timedelta

from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from .first_run import issue_code
from .models import FirstRunCode


class FirstRunTests(TestCase):
    def setUp(self):
        self.url = reverse("first-run")
        self.password = "a-long-passphrase-for-this-test"
        self.fields = {
            "username": "test-owner", "password1": self.password, "password2": self.password,
        }

    def test_https_setup_consumes_code_and_creates_regular_owner(self):
        token = issue_code()
        self.assertNotEqual(token, FirstRunCode.objects.get(pk=1).digest)
        self.assertContains(self.client.get(self.url, secure=True), "Set up Codex Manager")
        response = self.client.post(self.url, {**self.fields, "setup_code": "x" * 43}, secure=True)
        self.assertContains(response, "Enter the current setup code")
        self.assertFalse(get_user_model().objects.exists())

        response = self.client.post(self.url, {**self.fields, "setup_code": token}, secure=True)
        self.assertRedirects(response, reverse("login"), fetch_redirect_response=False)
        owner = get_user_model().objects.get()
        self.assertTrue(owner.check_password(self.password))
        self.assertTrue(owner.has_perm("registry.manage_projects"))
        self.assertFalse(owner.is_staff)
        self.assertEqual(self.client.get(self.url, secure=True).status_code, 404)
        with self.assertRaises(ValidationError):
            issue_code()

    def test_reissue_invalidates_old_code_and_expiry_closes_form(self):
        old = issue_code()
        issue_code()
        response = self.client.post(self.url, {**self.fields, "setup_code": old}, secure=True)
        self.assertContains(response, "Enter the current setup code")
        FirstRunCode.objects.update(expires_at=timezone.now() - timedelta(seconds=1))
        self.assertEqual(self.client.get(self.url, secure=True).status_code, 404)

    def test_existing_user_prevents_first_run(self):
        get_user_model().objects.create_user(username="existing-user")
        with self.assertRaises(ValidationError):
            issue_code()
