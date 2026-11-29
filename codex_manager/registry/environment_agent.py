import base64
import json
import os
from pathlib import Path
import pwd
import resource
import shlex
import socket
import struct
import subprocess
from tempfile import TemporaryDirectory
from uuid import UUID

from django.conf import settings
from django.utils import timezone

from . import resources
from .environment_cli import OUTPUT_LIMIT, REQUEST_LIMIT
from .lab_provider import _ssh
from .models import Project, TestEnvironment
from .operations import OperationConflict


ACCOUNT_MARKER = "Codex Manager project "
SSH_LIMIT_SECONDS = 60


def project_for_uid(uid):
    try:
        account = pwd.getpwuid(uid)
        if not account.pw_gecos.startswith(ACCOUNT_MARKER):
            raise ValueError
        project_id = UUID(account.pw_gecos.removeprefix(ACCOUNT_MARKER))
        if account.pw_name != "cm-" + project_id.hex[:24]:
            raise ValueError
        project = Project.objects.get(pk=project_id, state=Project.State.READY)
        if account.pw_dir != str(settings.PROJECTS_DIR / project.slug):
            raise ValueError
        return project
    except (KeyError, ValueError, Project.DoesNotExist):
        raise OperationConflict("Run this command from an active project account.") from None


def ssh_command(environment, command):
    try:
        endpoint = _ssh(environment.ssh)
        state = Path(os.environ["CODEX_MANAGER_PROXMOX_STATE_DIR"])
    except (ValueError, KeyError):
        raise OperationConflict("SSH is unavailable for this VM.") from None
    key = state / str(environment.pk) / "id_ed25519"
    if not state.is_absolute() or not key.is_file():
        raise OperationConflict("The VM SSH credential is unavailable.")
    seconds = min(SSH_LIMIT_SECONDS, (environment.expires_at - timezone.now()).total_seconds())
    if seconds <= 0:
        raise OperationConflict("The test VM has expired.")
    with TemporaryDirectory() as folder:
        known_hosts = Path(folder) / "known_hosts"
        known_hosts.write_text(f"codex-manager-test-vm {endpoint.host_key}\n", encoding="ascii")
        with (Path(folder) / "stdout").open("w+b") as stdout, (Path(folder) / "stderr").open("w+b") as stderr:
            # This limit applies for the lifetime of the per-connection service.
            resource.setrlimit(resource.RLIMIT_FSIZE, (OUTPUT_LIMIT, OUTPUT_LIMIT))
            try:
                result = subprocess.run([
                    "/usr/bin/ssh", "-F", "/dev/null", "-T", "-n",
                    "-o", "BatchMode=yes", "-o", "IdentitiesOnly=yes",
                    "-o", "IdentityAgent=none", "-o", "ForwardAgent=no",
                    "-o", "ClearAllForwardings=yes", "-o", "ConnectTimeout=5",
                    "-o", "StrictHostKeyChecking=yes", "-o", "HostKeyAlgorithms=ssh-ed25519",
                    "-o", f"UserKnownHostsFile={known_hosts}", "-o", "GlobalKnownHostsFile=/dev/null",
                    "-o", "HostKeyAlias=codex-manager-test-vm",
                    "-i", str(key), "-p", str(endpoint.port), "-l", endpoint.username,
                    "--", endpoint.host, shlex.join(command),
                ], env={"LANG": "C.UTF-8", "PATH": "/usr/bin:/bin"},
                    timeout=seconds, stdout=stdout, stderr=stderr, check=False)
            except subprocess.TimeoutExpired:
                raise OperationConflict("The SSH command timed out.") from None
            if stdout.tell() + stderr.tell() > OUTPUT_LIMIT or result.returncode < 0:
                raise OperationConflict("The SSH command exceeded the output limit.")
            stdout.seek(0)
            stderr.seek(0)
            return {
                "status": result.returncode,
                "stdout": base64.b64encode(stdout.read()).decode("ascii"),
                "stderr": base64.b64encode(stderr.read()).decode("ascii"),
            }


def dispatch(uid, request):
    if not isinstance(request, dict) or set(request) != {"action", "command"}:
        raise OperationConflict("Invalid request.")
    action, command = request["action"], request["command"]
    if action not in ("create", "status", "delete", "ssh") or not isinstance(command, list):
        raise OperationConflict("Invalid request.")
    if (action == "ssh") != bool(command) or any(
        not isinstance(argument, str) or "\0" in argument for argument in command
    ):
        raise OperationConflict("Invalid command.")
    project = project_for_uid(uid)
    if action == "create":
        environment = resources.queue_environment(project, agent=True)
    else:
        environment = project.environments.exclude(state=TestEnvironment.State.DELETED).first()
        if environment and action == "delete":
            resources.request_deletion(environment)
            environment.refresh_from_db()
        if action == "ssh":
            if not environment or environment.state != TestEnvironment.State.READY or not environment.ssh:
                raise OperationConflict("Wait until the project's VM has verified SSH.")
            return ssh_command(environment, command)
    if not environment:
        return {"state": "absent"}
    return {
        "state": environment.state,
        "expires_at": environment.expires_at.isoformat(),
        "ssh_verified": bool(environment.ssh and environment.expires_at > timezone.now()),
        "message": environment.error,
    }


def serve():
    with socket.socket(fileno=os.dup(0)) as client:
        client.settimeout(5)
        _, uid, _ = struct.unpack("3i", client.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12))
        try:
            with client.makefile("rb") as incoming:
                raw = incoming.readline(REQUEST_LIMIT + 1)
            if len(raw) > REQUEST_LIMIT or not raw.endswith(b"\n"):
                raise OperationConflict("Invalid request.")
            reply = dispatch(uid, json.loads(raw))
        except OperationConflict as error:
            reply = {"error": str(error)}
        except (OSError, ValueError, RecursionError):
            reply = {"error": "The project VM request could not be completed."}
        client.sendall(json.dumps(reply).encode("ascii") + b"\n")
