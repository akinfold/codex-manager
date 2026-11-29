import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from .github_app import (
    GithubApp, GithubCheckoutError, GithubConfigurationError, GithubError, GithubPermissionError,
)
from . import github_checkout


class GithubAppTests(unittest.TestCase):
    def setUp(self):
        self.app = GithubApp(12, 34, "/protected/key.pem", "/protected/checkouts")

    def test_missing_configuration_has_safe_message(self):
        with patch.dict(os.environ, {}, clear=True):
            with self.assertRaises(GithubConfigurationError) as caught:
                GithubApp.from_environment()
        self.assertNotIn("key.pem", str(caught.exception))

    def test_each_operation_gets_scoped_permissions_and_revokes_token(self):
        with patch.object(self.app, "_jwt", return_value="signed-app-jwt"), patch.object(
            self.app, "_request", side_effect=[{"token": "secret_token"}, {}, {"token": "other_token"}, {}],
        ) as request:
            with self.app.installation_token(123) as token:
                self.assertEqual(token, "secret_token")
            with self.app.installation_token(123, write=True, write_authorized=True):
                pass
        self.assertEqual(request.call_args_list[0].args[3], {
            "repository_ids": [123], "permissions": {"metadata": "read", "contents": "read"},
        })
        self.assertEqual(request.call_args_list[1].args, ("DELETE", "/installation/token", "secret_token"))
        self.assertEqual(request.call_args_list[2].args[3]["permissions"]["contents"], "write")

    def test_write_requires_explicit_authorization_and_repository(self):
        with patch.object(self.app, "_request") as request:
            for args in ({"write": True}, {"repository_id": 5, "write": True},
                         {"repository_id": 5, "write": True, "write_authorized": "true"}):
                with self.assertRaises(GithubPermissionError):
                    with self.app.installation_token(**args):
                        self.fail("Write token was issued")
            request.assert_not_called()

    def test_discovery_uses_metadata_only_and_private_stable_ids(self):
        with patch.object(self.app, "_jwt", return_value="jwt"), patch.object(self.app, "_request", side_effect=[
            {"token": "secret"}, {"repositories": [
                {"id": 6, "full_name": "example/private", "private": True},
                {"id": 7, "full_name": "example/public", "private": False},
            ]}, {},
        ]) as request:
            self.assertEqual(self.app.repositories(), [
                {"id": 6, "full_name": "example/private", "private": True},
                {"id": 7, "full_name": "example/public", "private": False},
            ])
            self.assertEqual(request.call_args_list[0].args[3], {"permissions": {"metadata": "read"}})

    def test_clone_resolves_name_by_scoped_stable_id(self):
        with patch.object(self.app, "_jwt", return_value="jwt"), patch.object(self.app, "_request", side_effect=[
            {"token": "secret"}, {"id": 6, "full_name": "example/renamed", "private": True}, {},
        ]) as request, patch.object(github_checkout, "clone", return_value=Path("/protected/checkouts/project-6")) as clone:
            self.app.clone(6, "/protected/checkouts/project-6")
        self.assertEqual(request.call_args_list[1].args, ("GET", "/repositories/6", "secret"))
        self.assertEqual(clone.call_args.args[:2], ("example/renamed", "secret"))

    def test_denial_and_existing_tree_operations_do_not_modify_checkout(self):
        with tempfile.TemporaryDirectory() as directory:
            marker = Path(directory) / "work"
            marker.write_text("uncommitted changes")
            with self.assertRaises(GithubCheckoutError):
                self.app.fetch(6, directory)
            with self.assertRaises(GithubCheckoutError):
                self.app.push(6, directory, write_authorized=True)
            with patch.object(self.app, "_jwt", side_effect=GithubPermissionError()):
                with self.assertRaises(GithubPermissionError):
                    self.app.clone(6, directory)
            self.assertEqual(marker.read_text(), "uncommitted changes")

    def test_provider_response_and_credentials_are_never_error_text(self):
        import urllib.error
        error = urllib.error.HTTPError("https://api.github.com", 403, "secret-body-token", {}, None)
        with patch("urllib.request.OpenerDirector.open", side_effect=error):
            with self.assertRaises(GithubPermissionError) as caught:
                self.app._request("GET", "/installation/repositories", "secret-token")
        self.assertNotIn("secret", str(caught.exception))


class GithubCheckoutTests(unittest.TestCase):
    def test_hermetic_git_environment_has_no_parent_secrets_or_config(self):
        with patch.dict(os.environ, {"GIT_CONFIG_COUNT": "9", "HTTPS_PROXY": "https://attacker.invalid"}):
            env = github_checkout._environment(Path("/protected/home"), Path("/protected/helper"), 8)
        self.assertNotIn("GIT_CONFIG_COUNT", env)
        self.assertNotIn("HTTPS_PROXY", env)
        self.assertEqual(env["GIT_ALLOW_PROTOCOL"], "https")
        self.assertEqual(env["GIT_CONFIG_GLOBAL"], "/dev/null")
        command = github_checkout._command()
        self.assertIn("core.hooksPath=/dev/null", command)
        self.assertIn("credential.helper=", command)
        self.assertIn("http.followRedirects=false", command)

    def test_clone_keeps_credentials_out_of_arguments_config_and_published_tree(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            target = root / "project-6"
            calls = []

            def fake_run(arguments, env, token_fd, cwd):
                calls.append(arguments)
                self.assertNotIn("secret_token", json.dumps(arguments) + json.dumps(env))
                self.assertEqual(os.read(token_fd, 4096), b"secret_token\n" if len(calls) == 1 else b"")
                if len(calls) == 1:
                    checkout = root / arguments[-1]
                    checkout.mkdir()
                    (checkout / "tracked").write_text("content")

            def fake_publish(stage_fd, root_fd, name):
                os.rename("repository", name, src_dir_fd=stage_fd, dst_dir_fd=root_fd)

            with patch.object(github_checkout, "_run", side_effect=fake_run), patch.object(
                github_checkout, "_publish", side_effect=fake_publish,
            ):
                self.assertEqual(github_checkout.clone("example/private", "secret_token", target, root), target)
            self.assertEqual((target / "tracked").read_text(), "content")
            self.assertEqual([path.name for path in root.iterdir()], ["project-6"])
            self.assertIn("--no-checkout", calls[0])
            self.assertIn("--no-recurse-submodules", calls[0])

    def test_existing_or_symlinked_or_unprotected_destination_is_rejected(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            existing = root / "existing"
            existing.mkdir()
            (existing / "marker").write_text("keep")
            linked = root / "linked"
            linked.symlink_to(existing, target_is_directory=True)
            with patch.object(github_checkout, "_run") as run:
                for target in (existing, linked, root / ".." / "escape"):
                    with self.assertRaises(GithubCheckoutError):
                        github_checkout.clone("example/private", "secret", target, root)
                root.chmod(0o750)
                with self.assertRaises(GithubCheckoutError):
                    github_checkout.clone("example/private", "secret", root / "new", root)
                run.assert_not_called()
            self.assertEqual((existing / "marker").read_text(), "keep")

    def test_failed_clone_removes_staging_and_preserves_existing_files(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            marker = root / "marker"
            marker.write_text("keep")
            with patch.object(github_checkout, "_run", side_effect=GithubCheckoutError()):
                with self.assertRaises(GithubCheckoutError):
                    github_checkout.clone("example/private", "secret", root / "new", root)
            self.assertEqual([path.name for path in root.iterdir()], ["marker"])


if __name__ == "__main__":
    unittest.main()
