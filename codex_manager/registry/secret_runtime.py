#!/usr/bin/python3 -I
"""Encrypt scoped secrets and supervise a fixed remote diagnostic process."""

import base64
from dataclasses import dataclass
import ipaddress
import json
import math
import os
from pathlib import Path
import re
import select
import signal
import stat
import subprocess
import sys
import time
from uuid import UUID

from cryptography.fernet import Fernet, InvalidToken

MAX_SECRET_BYTES = 4096
RUNNER_PATH = "/usr/local/libexec/codex-manager-secret-runner"


class SecretRuntimeError(Exception):
    """Report a failure without including secret material or subprocess output."""


@dataclass(frozen=True)
class SecretScope:
    project_id: str
    job_id: str
    environment_id: str
    name: str
    expires_at: int

    def context(self):
        try:
            project = str(UUID(str(self.project_id)))
            job = str(UUID(str(self.job_id)))
        except (ValueError, TypeError, AttributeError):
            raise SecretRuntimeError("Invalid secret scope.") from None
        if (not isinstance(self.environment_id, str) or not self.environment_id
                or len(self.environment_id) > 240
                or not isinstance(self.name, str) or not self.name or len(self.name) > 120
                or type(self.expires_at) is not int or self.expires_at <= 0):
            raise SecretRuntimeError("Invalid secret scope.")
        return {"project": project, "job": job, "environment": self.environment_id,
                "name": self.name, "expires": self.expires_at, "version": 1}


class SecretCipher:
    def __init__(self, key):
        try:
            self._fernet = Fernet(key)
        except (ValueError, TypeError):
            raise SecretRuntimeError("Secret encryption key is unavailable.") from None

    @classmethod
    def from_credential(cls, path):
        """Read a separate mode-0600/0400 systemd credential, without symlinks."""
        try:
            fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
            with os.fdopen(fd, "rb") as stream:
                details = os.fstat(stream.fileno())
                if not stat.S_ISREG(details.st_mode) or details.st_mode & 0o077:
                    raise SecretRuntimeError("Secret encryption key is unavailable.")
                key = stream.read(1024).strip()
            return cls(key)
        except (OSError, ValueError):
            raise SecretRuntimeError("Secret encryption key is unavailable.") from None

    def encrypt(self, value, scope):
        context = scope.context()
        if time.time() >= scope.expires_at:
            raise SecretRuntimeError("Secret lease has expired.")
        if not isinstance(value, bytes) or not 1 <= len(value) <= MAX_SECRET_BYTES:
            raise SecretRuntimeError("Invalid secret value.")
        payload = {"scope": context, "value": base64.b64encode(value).decode("ascii")}
        return self._fernet.encrypt(_json(payload)).decode("ascii")

    def decrypt(self, token, scope):
        context = scope.context()
        if time.time() >= scope.expires_at:
            raise SecretRuntimeError("Secret lease has expired.")
        try:
            payload = json.loads(self._fernet.decrypt(token.encode("ascii")))
            if payload["scope"] != context:
                raise ValueError
            value = base64.b64decode(payload["value"], validate=True)
            if not 1 <= len(value) <= MAX_SECRET_BYTES:
                raise ValueError
            return value
        except (InvalidToken, ValueError, KeyError, TypeError, AttributeError, UnicodeError):
            raise SecretRuntimeError("Secret scope or ciphertext is invalid.") from None


def _json(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode("ascii")


@dataclass(frozen=True)
class SSHEndpoint:
    """Hold a trusted, enrolled target; callers must not build this from form data."""

    host: str
    user: str
    identity_file: str
    known_hosts_file: str
    port: int = 22

    def command(self):
        try:
            ipaddress.ip_address(self.host)
            valid_host = "%" not in self.host
        except ValueError:
            valid_host = bool(re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9.-]{0,252}", self.host))
        if (not valid_host or not re.fullmatch(r"[a-z_][a-z0-9_-]{0,31}", self.user)
                or type(self.port) is not int or not 1 <= self.port <= 65535
                or not Path(self.identity_file).is_absolute()
                or not Path(self.known_hosts_file).is_absolute()):
            raise SecretRuntimeError("Invalid enrolled SSH endpoint.")
        return ["/usr/bin/ssh", "-F", "/dev/null", "-T", "-o", "BatchMode=yes",
                "-o", "StrictHostKeyChecking=yes", "-o", "IdentitiesOnly=yes",
                "-o", "ConnectTimeout=10", "-o", "ServerAliveInterval=1",
                "-o", "ServerAliveCountMax=2", "-o", "ClearAllForwardings=yes",
                "-o", "PermitLocalCommand=no", "-o", "LogLevel=QUIET",
                "-o", "GlobalKnownHostsFile=/dev/null",
                "-o", f"UserKnownHostsFile={self.known_hosts_file}",
                "-i", self.identity_file, "-p", str(self.port), "-l", self.user,
                self.host, RUNNER_PATH, "--remote-runner"]


@dataclass(frozen=True)
class RuntimeResult:
    state: str
    returncode: int | None = None


def _kill_group(process):
    try:
        os.killpg(process.pid, signal.SIGKILL)
    except ProcessLookupError:
        pass
    process.wait()


def run_ssh_diagnostic(cipher, token, scope, endpoint, *, authorized, duration=2):
    """Deliver a secret over stdin while an external authorization lease stays valid.

    The callback must reread current revocation, project, job and environment state.
    It runs before launch and at least every 0.1 seconds during supervision.
    Only the fixed diagnostic consumer is supported; it never returns secret output.
    """
    if not isinstance(duration, (int, float)) or not math.isfinite(duration) or not 0 < duration <= 300:
        raise SecretRuntimeError("Invalid diagnostic duration.")
    command = endpoint.command()
    if not authorized():
        return RuntimeResult("revoked")
    value = cipher.decrypt(token, scope)
    frame = _json({"scope": scope.context(), "value": base64.b64encode(value).decode("ascii"),
                   "duration": duration}) + b"\n"
    process = None
    try:
        # SSH gets neither the web service's environment nor a secret-bearing argv.
        process = subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL,
                                   stderr=subprocess.DEVNULL, env={}, start_new_session=True, bufsize=0)
        fd = process.stdin.fileno()
        os.set_blocking(fd, False)
        pending = memoryview(frame)
        del value, frame
        deadline = time.monotonic() + duration + 20
        while True:
            if time.time() >= scope.expires_at:
                return RuntimeResult("expired")
            if not authorized():
                return RuntimeResult("revoked")
            code = process.poll()
            if code is not None:
                return RuntimeResult("completed" if code == 0 else "failed", code)
            if time.monotonic() >= deadline:
                return RuntimeResult("failed")
            if not pending:
                pending = memoryview(b".\n")
            try:
                pending = pending[os.write(fd, pending):]
            except BlockingIOError:
                pass
            time.sleep(0.1)
    except (OSError, subprocess.SubprocessError):
        return RuntimeResult("failed")
    finally:
        if process is not None:
            # Closing stdin also tells the remote supervisor to kill its group.
            try:
                process.stdin.close()
            except OSError:
                pass
            _kill_group(process)


# This consumer has no caller-selected code, command, path, or output destination.
_DIAGNOSTIC = "import sys,time; value=sys.stdin.buffer.read(); assert value; del value; time.sleep(float(sys.argv[1]))"


def remote_runner(stream=None):
    """Run as a dedicated unprivileged target account using an SSH stdin lease."""
    stream = stream or sys.stdin.buffer
    process = None
    try:
        if os.getuid() == 0:
            raise SecretRuntimeError("The target runner requires a dedicated unprivileged account.")
        line = stream.readline(12000)
        if not line.endswith(b"\n"):
            return 1
        frame = json.loads(line)
        scope = frame["scope"]
        expected = SecretScope(scope["project"], scope["job"], scope["environment"],
                               scope["name"], scope["expires"])
        if scope != expected.context() or time.time() >= expected.expires_at:
            return 1
        duration = frame["duration"]
        if type(duration) not in (int, float) or not math.isfinite(duration) or not 0 < duration <= 300:
            return 1
        value = base64.b64decode(frame["value"], validate=True)
        if not 1 <= len(value) <= MAX_SECRET_BYTES:
            return 1
        process = subprocess.Popen(["/usr/bin/python3", "-I", "-c", _DIAGNOSTIC, str(duration)],
                                   stdin=subprocess.PIPE, stdout=subprocess.DEVNULL,
                                   stderr=subprocess.DEVNULL, env={}, start_new_session=True)
        process.stdin.write(value)
        process.stdin.close()
        del value, frame, line
        deadline = time.monotonic() + 2
        while process.poll() is None:
            if time.time() >= expected.expires_at or time.monotonic() >= deadline:
                return 1
            ready, _, _ = select.select([stream], [], [], 0.1)
            if ready:
                # Read unbuffered bytes: a buffered readline can hide heartbeats from select.
                heartbeat = os.read(stream.fileno(), 4096)
                if not heartbeat or any(byte not in (10, 46) for byte in heartbeat):
                    return 1
                deadline = time.monotonic() + 2
        return 0 if process.returncode == 0 else 1
    except (OSError, ValueError, KeyError, TypeError, SecretRuntimeError):
        return 1
    finally:
        if process is not None:
            _kill_group(process)


if __name__ == "__main__":
    if sys.argv[1:] == ["--remote-runner"]:
        # Avoid read-ahead swallowing the first heartbeat after the JSON frame.
        with os.fdopen(os.dup(0), "rb", buffering=0) as input_stream:
            raise SystemExit(remote_runner(input_stream))
    raise SystemExit(2)
