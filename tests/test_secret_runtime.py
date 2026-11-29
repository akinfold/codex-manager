import base64
from dataclasses import replace
import io
import json
import os
from pathlib import Path
import subprocess
import tempfile
import time
import unittest
from unittest.mock import Mock, patch
from uuid import uuid4

from cryptography.fernet import Fernet

from codex_manager.registry import secret_runtime as runtime


class SecretRuntimeTests(unittest.TestCase):
    def setUp(self):
        self.scope = runtime.SecretScope(str(uuid4()), str(uuid4()), "opaque-environment-id",
                                         "SERVICE_TOKEN", int(time.time()) + 60)
        self.cipher = runtime.SecretCipher(Fernet.generate_key())
        self.secret = b"sensitive-value-do-not-log"
        self.token = self.cipher.encrypt(self.secret, self.scope)
        self.endpoint = runtime.SSHEndpoint("192.0.2.17", "cm_runner", "/run/key", "/run/known_hosts")

    def test_cipher_authenticates_every_scope_field(self):
        self.assertEqual(self.cipher.decrypt(self.token, self.scope), self.secret)
        changes = {"project_id": str(uuid4()), "job_id": str(uuid4()),
                   "environment_id": "another-opaque-id", "name": "OTHER_TOKEN",
                   "expires_at": self.scope.expires_at + 1}
        for name, value in changes.items():
            with self.subTest(name=name), self.assertRaises(runtime.SecretRuntimeError):
                self.cipher.decrypt(self.token, replace(self.scope, **{name: value}))
        self.assertNotIn(self.secret.decode(), self.token)

    def test_wrong_key_and_tampering_fail_without_payload_in_error(self):
        for cipher, token in [(runtime.SecretCipher(Fernet.generate_key()), self.token),
                              (self.cipher, self.token[:-4] + "AAAA")]:
            with self.assertRaises(runtime.SecretRuntimeError) as error:
                cipher.decrypt(token, self.scope)
            self.assertNotIn(self.secret.decode(), str(error.exception))

    def test_expired_secret_cannot_be_decrypted_or_issued(self):
        with patch.object(runtime.time, "time", return_value=self.scope.expires_at):
            with self.assertRaises(runtime.SecretRuntimeError):
                self.cipher.decrypt(self.token, self.scope)
            with self.assertRaises(runtime.SecretRuntimeError):
                self.cipher.encrypt(self.secret, self.scope)

    def test_credential_requires_private_regular_file_and_rejects_symlink(self):
        with tempfile.TemporaryDirectory() as directory:
            key = Path(directory) / "key"
            key.write_bytes(Fernet.generate_key())
            key.chmod(0o600)
            runtime.SecretCipher.from_credential(key)
            key.chmod(0o640)
            with self.assertRaises(runtime.SecretRuntimeError):
                runtime.SecretCipher.from_credential(key)
            link = Path(directory) / "link"
            link.symlink_to(key)
            with self.assertRaises(runtime.SecretRuntimeError):
                runtime.SecretCipher.from_credential(link)

    def process(self):
        process = Mock()
        process.pid = 987654
        process.stdin = Mock()
        process.stdin.fileno.return_value = 91
        process.poll.return_value = None
        return process

    def test_revocation_prevents_launch(self):
        with patch.object(runtime.subprocess, "Popen") as launch:
            result = runtime.run_ssh_diagnostic(self.cipher, self.token, self.scope,
                                                self.endpoint, authorized=lambda: False)
        self.assertEqual(result.state, "revoked")
        launch.assert_not_called()

    def test_active_revocation_kills_group_and_secret_uses_stdin_only(self):
        process = self.process()
        authorized = Mock(side_effect=[True, True, False])
        with patch.object(runtime.subprocess, "Popen", return_value=process) as launch, \
                patch.object(runtime.os, "killpg") as kill, patch.object(runtime.time, "sleep"), \
                patch.object(runtime.os, "set_blocking") as set_blocking, \
                patch.object(runtime.os, "write", side_effect=lambda fd, data: len(data)) as write:
            result = runtime.run_ssh_diagnostic(self.cipher, self.token, self.scope,
                                                self.endpoint, authorized=authorized)
        self.assertEqual(result.state, "revoked")
        command = launch.call_args.args[0]
        self.assertNotIn(self.secret.decode(), repr(command))
        self.assertEqual(command[-2:], [runtime.RUNNER_PATH, "--remote-runner"])
        self.assertEqual(launch.call_args.kwargs["env"], {})
        self.assertEqual(launch.call_args.kwargs["stdout"], subprocess.DEVNULL)
        self.assertEqual(launch.call_args.kwargs["stderr"], subprocess.DEVNULL)
        self.assertIn("GlobalKnownHostsFile=/dev/null", command)
        set_blocking.assert_called_once_with(91, False)
        frame = json.loads(bytes(write.call_args.args[1]))
        self.assertEqual(base64.b64decode(frame["value"]), self.secret)
        kill.assert_called_once_with(process.pid, runtime.signal.SIGKILL)
        process.stdin.close.assert_called_once()
        process.wait.assert_called_once()

    def test_expiry_stops_running_process(self):
        process = self.process()
        with patch.object(runtime.subprocess, "Popen", return_value=process), \
                patch.object(runtime.os, "killpg") as kill, \
                patch.object(runtime.os, "set_blocking"), \
                patch.object(runtime.time, "time", side_effect=[self.scope.expires_at - 1, self.scope.expires_at]):
            result = runtime.run_ssh_diagnostic(self.cipher, self.token, self.scope,
                                                self.endpoint, authorized=lambda: True)
        self.assertEqual(result.state, "expired")
        kill.assert_called_once()

    def test_broken_pipe_still_kills_process_group(self):
        process = self.process()
        process.stdin.close.side_effect = BrokenPipeError
        with patch.object(runtime.subprocess, "Popen", return_value=process), \
                patch.object(runtime.os, "killpg") as kill, patch.object(runtime.os, "set_blocking"), \
                patch.object(runtime.os, "write", side_effect=BrokenPipeError):
            result = runtime.run_ssh_diagnostic(self.cipher, self.token, self.scope,
                                                self.endpoint, authorized=lambda: True)
        self.assertEqual(result.state, "failed")
        kill.assert_called_once()

    def test_stalled_stdin_does_not_prevent_revocation(self):
        process = self.process()
        authorized = Mock(side_effect=[True, True, True, False])
        with patch.object(runtime.subprocess, "Popen", return_value=process), \
                patch.object(runtime.os, "killpg") as kill, patch.object(runtime.os, "set_blocking"), \
                patch.object(runtime.os, "write", side_effect=BlockingIOError) as write, \
                patch.object(runtime.time, "sleep"):
            result = runtime.run_ssh_diagnostic(self.cipher, self.token, self.scope,
                                                self.endpoint, authorized=authorized)
        self.assertEqual(result.state, "revoked")
        self.assertEqual(write.call_count, 2)
        kill.assert_called_once()

    def test_remote_disconnect_kills_consumer_and_discards_output(self):
        frame = {"scope": self.scope.context(), "value": base64.b64encode(self.secret).decode(),
                 "duration": 10}
        read_fd, write_fd = os.pipe()
        os.write(write_fd, json.dumps(frame).encode() + b"\n")
        os.close(write_fd)
        process = self.process()
        with os.fdopen(read_fd, "rb", buffering=0) as stream, \
                patch.object(runtime.os, "getuid", return_value=1001), \
                patch.object(runtime.subprocess, "Popen", return_value=process) as launch, \
                patch.object(runtime.os, "killpg") as kill:
            self.assertEqual(runtime.remote_runner(stream), 1)
        self.assertEqual(process.stdin.write.call_args.args[0], self.secret)
        self.assertEqual(launch.call_args.kwargs["env"], {})
        self.assertEqual(launch.call_args.kwargs["stdout"], subprocess.DEVNULL)
        self.assertEqual(launch.call_args.kwargs["stderr"], subprocess.DEVNULL)
        self.assertNotIn(self.secret.decode(), repr(launch.call_args.args))
        kill.assert_called_once()

    def test_remote_runner_refuses_root(self):
        with patch.object(runtime.os, "getuid", return_value=0), \
                patch.object(runtime.subprocess, "Popen") as launch:
            self.assertEqual(runtime.remote_runner(io.BytesIO(b"")), 1)
        launch.assert_not_called()


if __name__ == "__main__":
    unittest.main()
