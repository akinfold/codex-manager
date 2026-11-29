"""Call the host's fixed lab broker without exposing infrastructure credentials.

The broker must reserve each project/request pair durably before provisioning,
return its stable identifier on retries, and retain deletion tombstones. Before
changing a resource it must verify both ownership keys and the external ID.
It must enforce expiry independently and verify the SSH endpoint and host key.
A timeout leaves the outcome unknown: callers must reconcile the same request.
"""

import base64
import binascii
from dataclasses import dataclass
from datetime import datetime, timezone
import ipaddress
import json
import os
import re
import selectors
import signal
import subprocess
import time
from uuid import UUID

COMMAND = ("/usr/local/libexec/codex-manager-labctl",)
PROFILE = "linux-test"
TIMEOUT = 30
MAX_RESPONSE = 16384
TOKEN = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}\Z")
USERNAME = re.compile(r"[a-z_][a-z0-9_-]{0,31}\Z")
HOSTNAME = re.compile(r"(?=.{1,253}\Z)[A-Za-z0-9](?:[A-Za-z0-9.-]*[A-Za-z0-9])?\Z")


class LabProviderError(Exception):
    """The broker is unavailable or returned an untrusted response."""


class LabOutcomeUnknown(LabProviderError):
    """Reconcile the same request before deciding whether a VM exists."""


@dataclass(frozen=True)
class SSHConnection:
    host: str
    port: int
    username: str
    host_key: str


@dataclass(frozen=True)
class LabResource:
    external_id: str
    state: str
    ssh: SSHConnection | None = None


def _uuid(value):
    return str(UUID(str(value)))


def _external_id(value):
    if not isinstance(value, str) or not TOKEN.fullmatch(value):
        raise ValueError("Invalid external resource identifier.")
    return value


def _object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("Duplicate broker response field.")
        result[key] = value
    return result


def _ssh(data):
    if not isinstance(data, dict) or set(data) != {"host", "port", "username", "host_key"}:
        raise ValueError("Invalid SSH connection fields.")
    host = data["host"]
    if not isinstance(host, str):
        raise ValueError("Invalid SSH host.")
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        if not HOSTNAME.fullmatch(host) or any(not label or len(label) > 63 or label.startswith("-") or label.endswith("-") for label in host.split(".")):
            raise ValueError("Invalid SSH host.") from None
    else:
        if address.is_unspecified or address.is_multicast or "%" in host:
            raise ValueError("Invalid SSH address.")
    port = data["port"]
    if type(port) is not int or not 1 <= port <= 65535:
        raise ValueError("Invalid SSH port.")
    if not isinstance(data["username"], str) or not USERNAME.fullmatch(data["username"]):
        raise ValueError("Invalid SSH username.")
    key = data["host_key"]
    if not isinstance(key, str) or not key.startswith("ssh-ed25519 ") or len(key) > 256:
        raise ValueError("Invalid SSH host key.")
    raw = base64.b64decode(key.removeprefix("ssh-ed25519 "), validate=True)
    if len(raw) != 51 or raw[:19] != b"\x00\x00\x00\x0bssh-ed25519\x00\x00\x00\x20":
        raise ValueError("Invalid SSH host key.")
    return SSHConnection(**data)


def _exchange(payload):
    # A clean environment prevents inherited cloud tokens and SSH agents from
    # crossing the broker boundary. The installed executable owns its transport.
    try:
        with subprocess.Popen(
            COMMAND, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL, env={"LANG": "C.UTF-8", "PATH": "/usr/bin:/bin"},
            cwd="/", start_new_session=True,
        ) as process:
            try:
                process.stdin.write(json.dumps(payload, separators=(",", ":")).encode("ascii"))
                process.stdin.close()
                deadline = time.monotonic() + TIMEOUT
                output = bytearray()
                with selectors.DefaultSelector() as selector:
                    selector.register(process.stdout, selectors.EVENT_READ)
                    while selector.get_map():
                        remaining = deadline - time.monotonic()
                        if remaining <= 0 or not selector.select(remaining):
                            raise LabOutcomeUnknown("Lab broker timed out; reconcile this request.")
                        chunk = process.stdout.read1(MAX_RESPONSE + 1)
                        if not chunk:
                            selector.unregister(process.stdout)
                        output.extend(chunk)
                        if len(output) > MAX_RESPONSE:
                            raise LabOutcomeUnknown("Lab broker response exceeded its limit.")
                process.wait(timeout=max(0.001, deadline - time.monotonic()))
                if process.returncode:
                    raise LabOutcomeUnknown("Lab broker failed; reconcile this request.")
                return bytes(output)
            except BaseException:
                try:
                    os.killpg(process.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                process.wait()
                raise
    except FileNotFoundError:
        raise LabProviderError("Lab broker is not installed.") from None
    except (OSError, subprocess.SubprocessError):
        raise LabOutcomeUnknown("Lab broker is unavailable; reconcile this request.") from None


class LabProvider:
    def create(self, project_id, request_id, expires_at, *, external_id=None):
        if not isinstance(expires_at, datetime) or expires_at.utcoffset() is None:
            raise ValueError("VM expiry must include a time zone.")
        return self._call("create", project_id, request_id, external_id,
                          expires_at=expires_at.astimezone(timezone.utc).isoformat())

    def reconcile(self, project_id, request_id, *, external_id=None):
        return self._call("reconcile", project_id, request_id, external_id)

    def delete(self, project_id, request_id, external_id):
        _external_id(external_id)
        return self._call("delete", project_id, request_id, external_id)

    def _call(self, action, project_id, request_id, external_id, **extra):
        payload = {"version": 1, "action": action, "project_id": _uuid(project_id),
                   "request_id": _uuid(request_id), "profile": PROFILE,
                   "external_id": _external_id(external_id) if external_id is not None else None,
                   **extra}
        raw = _exchange(payload)
        try:
            data = json.loads(raw, object_pairs_hook=_object)
            if not isinstance(data, dict) or set(data) != {
                "version", "project_id", "request_id", "profile", "external_id", "state", "ssh"
            }:
                raise ValueError("Invalid broker response fields.")
            if type(data["version"]) is not int or data["version"] != 1:
                raise ValueError("Unsupported broker protocol.")
            if any(data[key] != payload[key] for key in ("project_id", "request_id", "profile")):
                raise ValueError("Broker resource ownership mismatch.")
            identifier = _external_id(data["external_id"])
            if external_id is not None and identifier != external_id:
                raise ValueError("Broker resource identifier changed.")
            state = data["state"]
            if state not in ("absent", "provisioning", "ready", "deleting", "deleted", "failed"):
                raise ValueError("Invalid broker resource state.")
            if action == "delete" and state not in ("deleting", "deleted"):
                raise ValueError("Broker did not accept deletion.")
            ssh = _ssh(data["ssh"]) if state == "ready" else None
            if state != "ready" and data["ssh"] is not None:
                raise ValueError("Inactive resource returned an SSH endpoint.")
            return LabResource(identifier, state, ssh)
        except (ValueError, TypeError, KeyError, UnicodeError, binascii.Error, RecursionError):
            raise LabOutcomeUnknown("Lab broker returned an invalid response; reconcile this request.") from None
