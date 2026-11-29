#!/usr/bin/python3 -I
import ctypes
import fcntl
import grp
import hashlib
import os
from pathlib import Path
import pwd
import re
import shutil
import stat
import subprocess
import sys
from contextlib import contextmanager
from uuid import UUID

PROJECTS = Path("/srv/codex/projects")
SERVICE_GROUP = "codex-manager-registry"
SLUG_PATTERN = re.compile(r"\A[a-z0-9]+(?:-[a-z0-9]+)*\Z")
DIR_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
MAX_ENTRIES = 10000
MAX_DEPTH = 64
AGENT_GUIDE = """# Project workspace

- Put project repositories in `repos/`.
- Use `assets/` for temporary files. The owner can clear this directory.
- Use connections and tools authorized for this project. Connection status is in Codex Manager.
- If a tool requests a manual sign-in, tell the owner which task needs attention.
- For a temporary Linux VM, use `codex-manager-env create`, `status`, `ssh -- COMMAND`, and `delete`. The owner controls VM creation in Environments.
"""


class AssetsChanged(Exception):
    pass


class ProjectRunning(Exception):
    pass


class TreeTooLarge(OSError):
    pass


@contextmanager
def directory(path, *, dir_fd=None):
    fd = os.open(path, DIR_FLAGS, dir_fd=dir_fd)
    try:
        yield fd
    finally:
        os.close(fd)


def mount_id(fd):
    with open(f"/proc/self/fdinfo/{fd}", encoding="ascii") as info:
        for line in info:
            if line.startswith("mnt_id:"):
                return int(line.split(":")[1])
    raise OSError("Mount identity is unavailable.")


def file_fingerprint(root_fd):
    root_mount = mount_id(root_fd)
    digest = hashlib.sha256()
    remaining = MAX_ENTRIES

    def walk(fd, prefix, depth):
        nonlocal remaining
        if depth > MAX_DEPTH:
            raise TreeTooLarge("The asset tree has too many levels.")
        names = []
        with os.scandir(fd) as entries:
            for entry in entries:
                if remaining == 0:
                    raise TreeTooLarge("The asset tree has too many entries.")
                names.append(entry.name)
                remaining -= 1
        names.sort()
        for name in names:
            relative = prefix + os.fsencode(name)
            details = os.stat(name, dir_fd=fd, follow_symlinks=False)
            digest.update(relative + b"\0")
            digest.update(repr((
                details.st_mode, details.st_dev, details.st_ino, details.st_size,
                details.st_mtime_ns, details.st_ctime_ns,
            )).encode("ascii") + b"\0")
            if stat.S_ISDIR(details.st_mode):
                with directory(name, dir_fd=fd) as child:
                    if mount_id(child) != root_mount:
                        raise OSError("The asset tree contains a mounted directory.")
                    walk(child, relative + b"/", depth + 1)
            elif stat.S_ISREG(details.st_mode):
                handle = os.open(name, os.O_PATH | os.O_NOFOLLOW, dir_fd=fd)
                try:
                    if mount_id(handle) != root_mount:
                        raise OSError("The asset tree contains a mounted file.")
                finally:
                    os.close(handle)
        return names

    names = walk(root_fd, b"", 0)
    return names, digest.hexdigest()


def _account(project_id, workspace):
    name = "cm-" + project_id.hex[:24]
    comment = f"Codex Manager project {project_id}"
    try:
        account = pwd.getpwnam(name)
    except KeyError:
        subprocess.run([
            "/usr/sbin/useradd", "--system", "--no-create-home", "--user-group",
            "--home-dir", str(workspace), "--shell", "/usr/sbin/nologin",
            "--comment", comment, name,
        ], check=True)
        account = pwd.getpwnam(name)
    if account.pw_gecos != comment or account.pw_dir != str(workspace):
        raise ValueError("Project account does not match the registry.")
    return account.pw_uid


def _writable_directory(path, uid, gid):
    path.mkdir(mode=0o700, exist_ok=True)
    os.chown(path, uid, gid, follow_symlinks=False)
    path.chmod(0o2750, follow_symlinks=False)
    subprocess.run([
        "/usr/bin/setfacl", "-m", "d:u::rwx,d:g::r-x,d:o::---", str(path),
    ], check=True)


def _check_workspace(workspace, project_id):
    with directory(workspace) as fd:
        marker = os.open(".project-id", os.O_RDONLY | os.O_NOFOLLOW, dir_fd=fd)
        with os.fdopen(marker) as stream:
            if stream.read(64).strip() != str(project_id):
                raise ValueError("Project directory does not match the registry.")


def _prepare(workspace, project_id, gid):
    if os.path.lexists(workspace):
        _check_workspace(workspace, project_id)
        return
    staging = PROJECTS / f".prepare-{project_id.hex}"
    uid = _account(project_id, workspace)
    staging.mkdir(mode=0o750, exist_ok=True)
    os.chown(staging, 0, gid)
    (staging / ".project-id").write_text(f"{project_id}\n")
    guide = staging / "AGENTS.md"
    guide.write_text(AGENT_GUIDE)
    os.chown(guide, 0, gid)
    guide.chmod(0o640)
    subprocess.run([
        "/usr/bin/setfacl", "-m", f"u:{uid}:r-x", str(staging),
    ], check=True)
    subprocess.run([
        "/usr/bin/setfacl", "-m", f"u:{uid}:r--", str(guide),
    ], check=True)
    for name in ("repos", "assets"):
        _writable_directory(staging / name, uid, gid)
    staging.rename(workspace)


def _require_idle(uid):
    for process in Path("/proc").iterdir():
        if not process.name.isdecimal():
            continue
        try:
            with (process / "status").open(encoding="utf-8", errors="replace") as status:
                for line in status:
                    if line.startswith("Uid:"):
                        if str(uid) in line.split()[1:]:
                            raise ProjectRunning
                        break
        except (FileNotFoundError, ProcessLookupError):
            continue


def _clean(workspace, project_id, gid, job_id, expected):
    _check_workspace(workspace, project_id)
    uid = _account(project_id, workspace)
    _require_idle(uid)
    trash = PROJECTS / ".asset-trash"
    trash.mkdir(mode=0o700, exist_ok=True)
    retired = trash / f"{job_id.hex}-retired"
    receipt = trash / f"{job_id.hex}-done"
    assets = workspace / "assets"
    if not receipt.exists():
        if not retired.exists():
            assets.rename(retired)
        try:
            with directory(retired) as fd:
                names, actual = file_fingerprint(fd)
            if not names or actual != expected:
                raise AssetsChanged
        except (AssetsChanged, OSError):
            retired.rename(assets)
            raise
        receipt.touch(mode=0o600)
    _writable_directory(assets, uid, gid)
    if retired.exists():
        _require_idle(uid)
        if not shutil.rmtree.avoids_symlink_attacks:
            raise RuntimeError("Safe directory deletion is unavailable.")
        shutil.rmtree(retired)


def _publish_checkout(workspace, project_id, repository_id, gid, *, check_only):
    _check_workspace(workspace, project_id)
    name = f"github-{repository_id}"
    key = f"{project_id.hex}-{repository_id}"
    staging = PROJECTS / ".github-staging"
    receipts = PROJECTS / ".github-receipts"
    receipts.mkdir(mode=0o700, exist_ok=True)
    record = receipts / key
    with directory(workspace / "repos") as repos_fd:
        try:
            current = os.stat(name, dir_fd=repos_fd, follow_symlinks=False)
        except FileNotFoundError:
            current = None
        if current is not None:
            expected = f"{current.st_dev}:{current.st_ino}\n"
            return 0 if stat.S_ISDIR(current.st_mode) and record.is_file() and record.read_text() == expected else 1
        if check_only:
            return 1
        uid = _account(project_id, workspace)
        with directory(staging) as staging_fd, directory(staging / key) as checkout:
            info = os.fstat(checkout)
            # The staging parent is accessible only to the trusted worker.
            subprocess.run(
                ["/usr/bin/chown", "-hR", "--", f"{uid}:{gid}", str(staging / key)],
                check=True,
            )
            os.fchmod(checkout, 0o2750)
            record.write_text(f"{info.st_dev}:{info.st_ino}\n")
            rename = ctypes.CDLL(None, use_errno=True).renameat2
            rename.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint]
            rename.restype = ctypes.c_int
            if rename(staging_fd, os.fsencode(key), repos_fd, os.fsencode(name), 1) != 0:
                return 1
    return 0

def main(args):
    if os.geteuid() != 0 or len(args) not in {3, 4, 5}:
        return 2
    action, slug, project_key, *extra = args
    if len(slug) > 48 or not SLUG_PATTERN.fullmatch(slug):
        return 2
    try:
        if action == "notes" and not extra:
            # Isolated Python omits the script directory. The installer makes
            # this directory and its parents writable only by root.
            sys.path.insert(0, str(Path(__file__).resolve().parent))
            import notes_mounts
            notes_mounts.host_namespace()
        project_id = UUID(project_key)
        gid = grp.getgrnam(SERVICE_GROUP).gr_gid
        workspace = PROJECTS / slug
        with (PROJECTS / ".system-helper.lock").open("a", encoding="ascii") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            if action == "prepare" and not extra:
                _prepare(workspace, project_id, gid)
            elif action == "notes" and not extra:
                _check_workspace(workspace, project_id)
                return notes_mounts.apply(workspace, project_id, sys.stdin.buffer)
            elif (
                action in {"check-checkout", "publish-checkout"} and len(extra) == 1
                and re.fullmatch(r"[1-9][0-9]{0,18}", extra[0])
            ):
                return _publish_checkout(
                    workspace, project_id, extra[0], gid, check_only=action == "check-checkout",
                )
            elif action == "clean-assets" and len(extra) == 2 and re.fullmatch(r"[0-9a-f]{64}", extra[1]):
                _clean(workspace, project_id, gid, UUID(extra[0]), extra[1])
            else:
                return 2
    except AssetsChanged:
        return 3
    except ProjectRunning:
        return 4
    except (OSError, KeyError, ValueError, RuntimeError, subprocess.SubprocessError):
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
