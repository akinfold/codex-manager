from datetime import datetime, timedelta, timezone
import base64
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from uuid import uuid4

from codex_manager.registry import proxmox_broker as module


KEY = "ssh-ed25519 " + base64.b64encode(b"\x00\x00\x00\x0bssh-ed25519\x00\x00\x00\x20" + b"k" * 32).decode()


class FakeAPI:
    def __init__(self):
        self.guest = None
        self.running = False
        self.calls = []
        self.fail_clone_reply = False
        self.task_running = False
        self.missing_status = 404

    def call(self, method, path, values=None):
        self.calls.append((method, path, values))
        if "/tasks/" in path:
            return {"status": "running"} if self.task_running else {"status": "stopped", "exitstatus": "OK"}
        if path.endswith("/qemu/9000/config"):
            return {"template": 1}
        if path == "/cluster/nextid?vmid=9001":
            if self.guest is not None:
                raise module.APIError(400)
            return "9001"
        if path.endswith("/clone"):
            self.guest = {"description": values["description"], "net0": "virtio,bridge=inherited", "net1": "virtio,bridge=unwanted", "cicustom": "inherited", "ciupgrade": 1}
            if self.fail_clone_reply:
                self.fail_clone_reply = False
                raise OSError("Lost reply")
            return "UPID:synthetic:clone"
        if path.endswith("/config"):
            if self.guest is None:
                raise module.APIError(self.missing_status)
            if method == "PUT":
                self.guest.update({key: value for key, value in values.items() if key != "delete"})
                for key in values.get("delete", "").split(","):
                    self.guest.pop(key, None)
                return None
            return dict(self.guest)
        if path.endswith("/status/current"):
            return {"status": "running" if self.running else "stopped"}
        if path.endswith("/status/start"):
            self.running = True
            return "UPID:synthetic:start"
        if path.endswith("/status/stop"):
            self.running = False
            return "UPID:synthetic:stop"
        if path.endswith("/agent/exec"):
            if values != {"command": ["/usr/bin/cat", "/etc/ssh/ssh_host_ed25519_key.pub"]}:
                raise AssertionError("Unexpected guest command")
            return {"pid": 42}
        if "/agent/exec-status?pid=42" in path:
            return {"exited": 1, "exitcode": 0, "out-data": KEY + " guest\n"}
        if method == "DELETE":
            self.guest = None
            return "UPID:synthetic:delete"
        raise AssertionError((method, path, values))


class BrokerTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        os.chmod(self.directory.name, 0o700)
        self.config = {"state_dir": self.directory.name, "node": "synthetic-node", "template_vmid": 9000, "bridge": "synthetic-bridge", "slots": [{"vmid": 9001, "ip": "192.0.2.2", "cidr": 30}], "username": "tester", "ssh_port": 22, "max_ttl_seconds": 86400}
        self.api = FakeAPI()
        self.broker = module.Broker(self.config, self.api)
        self.project, self.request_id = str(uuid4()), str(uuid4())
        self.data = {"version": 1, "action": "create", "profile": "linux-test", "project_id": self.project, "request_id": self.request_id, "external_id": None, "expires_at": (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat()}
        self.identifier = module.parse_request(json.dumps(self.data))[1]
        self.key = Path(self.directory.name) / self.request_id / "id_ed25519"
        self.key.parent.mkdir(mode=0o700)
        self.key.write_text("synthetic-private-key")
        self.key.chmod(0o600)
        Path(str(self.key) + ".pub").write_text(KEY)
        self.probe = patch.object(self.broker, "probe")
        self.probe.start()
        self.addCleanup(self.probe.stop)

    def call(self, action="create", external=None):
        data = self.data | {"action": action, "external_id": external}
        if action != "create":
            data.pop("expires_at")
        return self.broker.request(data, self.identifier)

    def ready(self):
        for index in range(12):
            result = self.call("create" if index == 0 else "reconcile")
            if result["state"] == "ready":
                return result
        self.fail("Guest did not become ready")

    def test_complete_lifecycle_and_exact_clone_marker(self):
        self.config["pool"] = "synthetic-pool"
        self.api.missing_status = 403
        ready = self.ready()
        self.assertEqual(ready["ssh"]["host_key"], KEY)
        self.assertEqual(self.api.guest["net0"], "virtio,bridge=synthetic-bridge,firewall=1")
        self.assertNotIn("net1", self.api.guest)
        self.assertNotIn("cicustom", self.api.guest)
        self.assertEqual(self.api.guest["ipconfig0"], "ip=192.0.2.2/30")
        self.assertNotIn("private", json.dumps(ready))
        clone = [call for call in self.api.calls if call[1].endswith("/clone")]
        self.assertEqual(len(clone), 1)
        self.assertIn("project=" + self.project, clone[0][2]["description"])
        self.assertEqual(clone[0][2]["pool"], "synthetic-pool")
        self.assertEqual(self.call(), ready)
        for _ in range(5):
            deleted = self.call("delete", self.identifier)
            if deleted["state"] == "deleted":
                break
        self.assertEqual(deleted["state"], "deleted")
        self.assertFalse(self.key.exists())
        self.assertFalse(Path(str(self.key) + ".pub").exists())
        with self.broker.connect() as db:
            self.assertEqual(db.execute("SELECT hostkey FROM resources").fetchone()[0], KEY)
        deletion = [call for call in self.api.calls if call[0] == "DELETE"]
        self.assertEqual(deletion[0][2], None)
        self.assertEqual(self.call()["state"], "deleted")
        self.assertEqual(len([call for call in self.api.calls if call[1].endswith("/clone")]), 1)

    def test_lost_clone_reply_recovers_after_restart(self):
        self.api.fail_clone_reply = True
        with self.assertRaises(OSError):
            self.call()
        broker = module.Broker(self.config, self.api)
        with broker.connect() as db:
            row = dict(db.execute("SELECT * FROM resources").fetchone())
        self.assertEqual(row["phase"], "clone-submitted")
        self.assertIsNotNone(row["slot"])
        self.call("reconcile")
        self.ready()
        self.assertEqual(len([call for call in self.api.calls if call[1].endswith("/clone")]), 1)

    def test_missing_config_after_lost_clone_reply_keeps_slot_reserved(self):
        self.api.fail_clone_reply = True
        with self.assertRaises(OSError):
            self.call()
        eventual_guest = self.api.guest
        for pending_config in (None, {"lock": "clone"}):
            self.api.guest = pending_config
            with self.assertRaisesRegex(module.BrokerError, "Clone outcome is unknown"):
                self.call("delete", self.identifier)
        second = self.data | {"request_id": str(uuid4())}
        second_id = module.parse_request(json.dumps(second))[1]
        with self.assertRaisesRegex(module.BrokerError, "No test VM slot"):
            self.broker.request(second, second_id)
        self.assertEqual(len([call for call in self.api.calls if call[1].endswith("/clone")]), 1)
        self.api.guest = eventual_guest
        self.assertEqual(self.call("delete", self.identifier)["state"], "deleting")
        self.assertEqual(self.call("delete", self.identifier)["state"], "deleted")

    def test_collision_or_missing_marker_prevents_any_mutation(self):
        for description in (None, "foreign-owner"):
            with self.subTest(description=description):
                self.api.guest = {} if description is None else {"description": description}
                self.api.calls.clear()
                with self.assertRaises(module.BrokerError):
                    self.call()
                self.assertTrue(all(call[0] == "GET" for call in self.api.calls))

    def test_deleted_slot_reused_but_old_request_cannot_delete_replacement(self):
        self.ready()
        for _ in range(5):
            if self.call("delete", self.identifier)["state"] == "deleted":
                break
        second = self.data | {"request_id": str(uuid4())}
        second_id = module.parse_request(json.dumps(second))[1]
        self.broker.request(second, second_id)
        self.api.calls.clear()
        self.assertEqual(self.call("delete", self.identifier)["state"], "deleted")
        self.assertEqual(self.api.calls, [])
        self.assertIsNotNone(self.api.guest)

    def test_request_uuid_cannot_move_between_projects(self):
        self.call()
        foreign = self.data | {"project_id": str(uuid4())}
        foreign_id = module.parse_request(json.dumps(foreign))[1]
        with self.assertRaises(module.BrokerError):
            self.broker.request(foreign, foreign_id)

    def test_active_slot_cannot_be_reserved_by_second_request(self):
        self.call()
        second = self.data | {"request_id": str(uuid4())}
        second_id = module.parse_request(json.dumps(second))[1]
        with self.assertRaises(module.BrokerError):
            self.broker.request(second, second_id)

    def test_async_task_blocks_configuration_until_finished(self):
        self.call()
        self.api.task_running = True
        self.api.calls.clear()
        self.assertEqual(self.call("reconcile")["state"], "provisioning")
        self.assertEqual(len(self.api.calls), 1)
        self.assertIn("/tasks/", self.api.calls[0][1])

    def test_foreign_marker_after_readiness_blocks_delete(self):
        self.ready()
        self.api.guest["description"] = "foreign"
        self.api.calls.clear()
        with self.assertRaises(module.BrokerError):
            self.call("delete", self.identifier)
        self.assertTrue(all(call[0] == "GET" for call in self.api.calls))

    def test_reconcile_reserves_absent_and_expiry_tombstones_without_clone(self):
        self.assertEqual(self.call("reconcile")["state"], "absent")
        self.data["expires_at"] = (datetime.now(timezone.utc) - timedelta(seconds=1)).isoformat()
        self.assertEqual(self.call()["state"], "deleted")
        self.assertEqual(self.api.calls, [])

    def test_only_exact_absent_500_is_treated_as_missing(self):
        self.call("reconcile")
        with self.broker.connect() as db:
            row = dict(db.execute("SELECT * FROM resources").fetchone())
        self.broker.allocate(row)
        exact = "Configuration file 'nodes/synthetic-node/qemu-server/9001.conf' does not exist"
        with patch.object(self.api, "call", side_effect=[module.APIError(500, exact), 9001]):
            self.assertIsNone(self.broker.owned(row))
        with patch.object(self.api, "call", side_effect=module.APIError(500, "permission denied")):
            with self.assertRaises(module.APIError):
                self.broker.owned(row)

    def test_denied_guest_read_requires_exact_free_slot_confirmation(self):
        self.ready()
        self.api.calls.clear()
        with patch.object(self.api, "call", side_effect=[module.APIError(403), module.APIError(400)]) as call:
            with self.assertRaises(module.APIError):
                self.call("delete", self.identifier)
            self.assertEqual(call.call_args.args, ("GET", "/cluster/nextid?vmid=9001"))
        with patch.object(self.api, "call", side_effect=[module.APIError(403), "9002"]):
            with self.assertRaises(module.BrokerError):
                self.call("delete", self.identifier)
        self.assertIsNotNone(self.api.guest)
        self.assertTrue(self.key.exists())

    def test_host_key_pin_and_private_key_are_scoped_to_request(self):
        self.ready()
        with self.broker.connect() as db:
            row = dict(db.execute("SELECT * FROM resources").fetchone())
        with patch.object(module.subprocess, "run") as run:
            module.Broker.probe(self.broker, row)
        command = run.call_args.args[0]
        self.assertIn(str(self.key), command)
        self.assertIn("StrictHostKeyChecking=yes", command)
        self.assertIn("GlobalKnownHostsFile=/dev/null", command)
        self.assertEqual((self.key.parent / "known_hosts").read_text(), "192.0.2.2 " + KEY + "\n")
        self.assertEqual(run.call_args.kwargs["env"], {"PATH": "/usr/bin:/bin"})

    def test_protocol_rejects_changed_identifier_duplicate_fields_and_credential_fields(self):
        for data in (self.data | {"external_id": "foreign"}, self.data | {"token": "forbidden"}):
            with self.assertRaises(module.BrokerError):
                module.parse_request(json.dumps(data))
        with self.assertRaises(module.BrokerError):
            module.parse_request('{"version":1,"version":1}')


class TransportAndConfigTests(unittest.TestCase):
    def test_delete_sends_no_request_body(self):
        api = module.ProxmoxAPI.__new__(module.ProxmoxAPI)
        api.config = {}
        api.authorization = "synthetic"
        with patch.object(module, "TLSConnection") as factory:
            connection = factory.return_value
            response = connection.getresponse.return_value
            response.status = 200
            response.read.return_value = b'{"data":null}'
            self.assertIsNone(api.call("DELETE", "/synthetic"))
        connection.request.assert_called_once_with(
            "DELETE", "/api2/json/synthetic", None, {"Authorization": "synthetic"},
        )

    def test_unix_transport_preserves_tls_ca_and_server_name(self):
        config = {"tls_server_name": "pve.example.test", "ca_file": "/synthetic/ca.pem", "api_port": 8006, "unix_socket": "/synthetic/api.sock"}
        with patch.object(module.ssl, "create_default_context") as context, patch.object(module.socket, "socket") as socket_factory:
            connection = module.TLSConnection(config)
            connection.connect()
        context.assert_called_once_with(cafile="/synthetic/ca.pem")
        socket_factory.assert_called_once_with(module.socket.AF_UNIX, module.socket.SOCK_STREAM)
        socket_factory.return_value.connect.assert_called_once_with("/synthetic/api.sock")
        context.return_value.wrap_socket.assert_called_once_with(socket_factory.return_value, server_hostname="pve.example.test")

    def test_configuration_defaults_and_rejected_storage_override(self):
        with tempfile.TemporaryDirectory() as temporary:
            config = {"state_dir": temporary, "node": "node", "template_vmid": 9000, "bridge": "testbridge", "slots": [{"vmid": 9001, "ip": "192.0.2.2", "cidr": 30}], "username": "tester", "tls_server_name": "pve.example.test", "ca_file": "/synthetic/ca.pem", "api_token_file": "/synthetic/token", "unix_socket": "/synthetic/api.sock", "pve_firewall": False}
            path = Path(temporary) / "config.json"
            path.write_text(json.dumps(config))
            loaded = module.load_config(path)
            self.assertFalse(loaded["pve_firewall"])
            self.assertEqual(loaded["api_port"], 8006)
            path.write_text(json.dumps(config | {"storage": "other-storage"}))
            with self.assertRaises(module.BrokerError):
                module.load_config(path)


if __name__ == "__main__":
    unittest.main()
