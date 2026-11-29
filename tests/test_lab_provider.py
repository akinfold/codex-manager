import base64
from datetime import datetime, timezone
import json
import sys
import sqlite3
import tempfile
from pathlib import Path
from concurrent.futures import ThreadPoolExecutor
import unittest
from unittest.mock import patch
from uuid import uuid4

from codex_manager.registry import lab_provider as lab


class LabProviderTests(unittest.TestCase):
    def setUp(self):
        self.project, self.request = uuid4(), uuid4()
        self.expiry = datetime(2030, 1, 1, tzinfo=timezone.utc)
        self.response = {
            "version": 1, "project_id": str(self.project),
            "request_id": str(self.request), "profile": "linux-test",
            "external_id": "synthetic-resource-1", "state": "provisioning", "ssh": None,
        }
        self.provider = lab.LabProvider()

    def invoke(self, action="create", external_id=None):
        if action == "create":
            return self.provider.create(self.project, self.request, self.expiry, external_id=external_id)
        if action == "reconcile":
            return self.provider.reconcile(self.project, self.request, external_id=external_id)
        return self.provider.delete(self.project, self.request, external_id)

    def test_create_sends_only_owned_profile_request_and_expiry(self):
        with patch.object(lab, "_exchange", return_value=json.dumps(self.response)) as exchange:
            result = self.invoke()
        self.assertEqual(result.external_id, "synthetic-resource-1")
        self.assertEqual(exchange.call_args.args[0], {
            "version": 1, "action": "create", "project_id": str(self.project),
            "request_id": str(self.request), "profile": "linux-test",
            "external_id": None, "expires_at": "2030-01-01T00:00:00+00:00",
        })

    def test_reconcile_after_unknown_create_uses_same_request(self):
        with patch.object(lab, "_exchange", side_effect=[lab.LabOutcomeUnknown("Timeout"), json.dumps(self.response)]):
            with self.assertRaises(lab.LabOutcomeUnknown):
                self.invoke()
            self.assertEqual(self.invoke("reconcile").external_id, "synthetic-resource-1")

    def test_ready_returns_pinned_structured_ssh(self):
        key = base64.b64encode(b"\x00\x00\x00\x0bssh-ed25519\x00\x00\x00\x20" + b"a" * 32).decode()
        self.response.update(state="ready", ssh={"host": "test.example", "port": 2222, "username": "tester", "host_key": "ssh-ed25519 " + key})
        with patch.object(lab, "_exchange", return_value=json.dumps(self.response)):
            self.assertEqual(self.invoke().ssh.port, 2222)

    def test_mismatched_or_extra_fields_never_return_resource(self):
        changes = [{"project_id": str(uuid4())}, {"request_id": str(uuid4())},
                   {"profile": "production"}, {"version": True}, {"token": "secret"},
                   {"ssh": {"host": "test.example"}}, {"state": "unknown"},
                   {"external_id": ""}, {"external_id": None}]
        for change in changes:
            with self.subTest(change=change), patch.object(lab, "_exchange", return_value=json.dumps(self.response | change)):
                with self.assertRaises(lab.LabOutcomeUnknown):
                    self.invoke()

    def test_persisted_identifier_cannot_change(self):
        with patch.object(lab, "_exchange", return_value=json.dumps(self.response)):
            with self.assertRaises(lab.LabOutcomeUnknown):
                self.invoke("reconcile", "different-resource")

    def test_delete_requires_exact_identifier_and_terminal_progress(self):
        with self.assertRaises(ValueError):
            self.invoke("delete", None)
        with patch.object(lab, "_exchange", return_value=json.dumps(self.response)):
            with self.assertRaises(lab.LabOutcomeUnknown):
                self.invoke("delete", "synthetic-resource-1")
        self.response["state"] = "deleted"
        with patch.object(lab, "_exchange", return_value=json.dumps(self.response)) as exchange:
            self.assertEqual(self.invoke("delete", "synthetic-resource-1").state, "deleted")
            self.assertEqual(exchange.call_args.args[0]["external_id"], "synthetic-resource-1")

    def test_invalid_json_duplicate_fields_and_sensitive_diagnostics_are_hidden(self):
        for raw in ["secret-token", '{"version":1,"version":1}', b"\xff", "[]"]:
            with self.subTest(raw=raw), patch.object(lab, "_exchange", return_value=raw):
                with self.assertRaises(lab.LabOutcomeUnknown) as caught:
                    self.invoke()
                self.assertNotIn("secret-token", str(caught.exception))

    def test_create_requires_timezone_and_valid_ownership(self):
        with patch.object(lab, "_exchange") as exchange:
            with self.assertRaises(ValueError):
                self.provider.create(self.project, self.request, datetime(2030, 1, 1))
            with self.assertRaises(ValueError):
                self.provider.reconcile("shell; command", self.request)
            exchange.assert_not_called()

    def test_ssh_rejects_options_credentials_and_invalid_host_keys(self):
        for ssh in [None, {"host": "-oProxyCommand=command"},
                    {"host": "test.example", "port": True, "username": "tester", "host_key": "ssh-ed25519 invalid"}]:
            self.response.update(state="ready", ssh=ssh)
            with self.subTest(ssh=ssh), patch.object(lab, "_exchange", return_value=json.dumps(self.response)):
                with self.assertRaises(lab.LabOutcomeUnknown):
                    self.invoke()


class BrokerTransportTests(unittest.TestCase):
    def run_program(self, program, payload=None, timeout=3):
        with patch.object(lab, "COMMAND", (sys.executable, "-c", program)), patch.object(lab, "TIMEOUT", timeout):
            return lab._exchange(payload or {"version": 1})

    def test_fixed_executable_and_clean_environment(self):
        program = 'import os,sys; sys.stdin.read(); sys.stdout.write(str(sorted(os.environ)))'
        with patch.dict("os.environ", {"SECRET_TOKEN": "must-not-cross", "SSH_AUTH_SOCK": "/secret"}):
            result = self.run_program(program)
        self.assertNotIn(b"SECRET_TOKEN", result)
        self.assertNotIn(b"SSH_AUTH_SOCK", result)
        self.assertEqual(lab.COMMAND, ("/usr/local/libexec/codex-manager-labctl",))

    def test_absent_broker_reports_unavailable(self):
        with patch.object(lab.subprocess, "Popen", side_effect=FileNotFoundError):
            with self.assertRaises(lab.LabProviderError):
                lab._exchange({})

    def test_output_bound_timeout_and_nonzero_are_unknown_outcomes(self):
        programs = ['import sys; sys.stdout.write("x" * 20000)',
                    'import time; time.sleep(5)',
                    'import sys; sys.stderr.write("secret"); sys.exit(1)']
        for program in programs:
            with self.subTest(program=program), self.assertRaises(lab.LabOutcomeUnknown) as caught:
                self.run_program(program, timeout=0.1)
            self.assertNotIn("secret", str(caught.exception))


class FixtureBrokerIntegrationTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.database = str(Path(self.temporary.name) / "receipts.sqlite3")
        fixture = str(Path(__file__).with_name("lab-broker-fixture"))
        self.command = patch.object(lab, "COMMAND", (sys.executable, fixture, self.database))
        self.command.start()
        self.addCleanup(self.command.stop)
        self.provider = lab.LabProvider()
        self.project, self.request = uuid4(), uuid4()
        self.expiry = datetime(2030, 1, 1, tzinfo=timezone.utc)

    def test_restart_reservation_create_delete_and_tombstone(self):
        reserved = self.provider.reconcile(self.project, self.request)
        self.assertEqual(reserved.state, "absent")
        ready = self.provider.create(self.project, self.request, self.expiry, external_id=reserved.external_id)
        self.assertEqual(ready.state, "ready")
        self.assertEqual(ready.ssh.username, "fixture")
        self.assertEqual(self.provider.create(self.project, self.request, self.expiry), ready)
        self.assertEqual(self.provider.reconcile(self.project, self.request), ready)
        deleted = self.provider.delete(self.project, self.request, ready.external_id)
        self.assertEqual(deleted.state, "deleted")
        self.assertEqual(self.provider.delete(self.project, self.request, ready.external_id), deleted)
        self.assertEqual(self.provider.create(self.project, self.request, self.expiry), deleted)
        with sqlite3.connect(self.database) as connection:
            self.assertEqual(connection.execute("SELECT count(*) FROM resources").fetchone()[0], 1)

    def test_lost_create_response_is_recovered_without_duplicate(self):
        exchange = lab._exchange

        def lose_reply(payload):
            exchange(payload)
            raise lab.LabOutcomeUnknown("Reply lost")

        with patch.object(lab, "_exchange", side_effect=lose_reply):
            with self.assertRaises(lab.LabOutcomeUnknown):
                self.provider.create(self.project, self.request, self.expiry)
        recovered = self.provider.reconcile(self.project, self.request)
        self.assertEqual(recovered.state, "ready")
        with sqlite3.connect(self.database) as connection:
            self.assertEqual(connection.execute("SELECT count(*) FROM resources").fetchone()[0], 1)

    def test_delete_cannot_target_different_project_or_request(self):
        ready = self.provider.create(self.project, self.request, self.expiry)
        for project, request in [(uuid4(), self.request), (self.project, uuid4())]:
            with self.subTest(project=project, request=request), self.assertRaises(lab.LabOutcomeUnknown):
                self.provider.delete(project, request, ready.external_id)
        self.assertEqual(self.provider.reconcile(self.project, self.request), ready)

    def test_expiry_is_enforced_by_broker_and_cannot_extend_on_replay(self):
        ready = self.provider.create(self.project, self.request, self.expiry)
        with self.assertRaises(lab.LabOutcomeUnknown):
            self.provider.create(self.project, self.request, datetime(2031, 1, 1, tzinfo=timezone.utc))
        with sqlite3.connect(self.database) as connection:
            connection.execute("UPDATE resources SET expires_at='2000-01-01T00:00:00+00:00'")
        self.assertEqual(self.provider.reconcile(self.project, self.request, external_id=ready.external_id).state, "deleted")
        self.assertEqual(self.provider.create(self.project, self.request, self.expiry).state, "deleted")

    def test_concurrent_retries_share_one_reservation(self):
        with ThreadPoolExecutor(max_workers=4) as executor:
            resources = list(executor.map(lambda _: self.provider.create(self.project, self.request, self.expiry), range(8)))
        self.assertTrue(all(resource == resources[0] for resource in resources))
        with sqlite3.connect(self.database) as connection:
            self.assertEqual(connection.execute("SELECT count(*) FROM resources").fetchone()[0], 1)


if __name__ == "__main__":
    unittest.main()
