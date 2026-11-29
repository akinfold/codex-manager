"""Apply one project's Obsidian mounts in the host mount namespace."""

import ctypes
import errno
import json
import os
from pathlib import Path
import pwd
import re
import signal
import stat
import subprocess
import tempfile
import time
from contextlib import ExitStack, contextmanager

from notes_policy import grants_access, valid_policy
from obsidian_sync import read_report

VAULT = Path("/var/lib/codex-manager-sync/vault")
ROOT = Path("/run/codex-manager-notes")
CONTROL = ROOT / ".control"
PINS = CONTROL / "source-pins.json"
DIR = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
LIBC = ctypes.CDLL(None, use_errno=True)
AT_EMPTY_PATH = 0x1000
OPEN_TREE_CLONE = 1
MOVE_MOUNT_F_EMPTY_PATH = 0x04
MOVE_MOUNT_T_EMPTY_PATH = 0x40
UMOUNT_NOFOLLOW = 8
MNT_DETACH = 2
MS_PRIVATE = 1 << 18
MASK_ATTRIBUTES = 0x1 | 0x2 | 0x4 | 0x8 | 0x200000  # RDONLY, NOSUID, NODEV, NOEXEC, NOSYMFOLLOW
STATX_MNT_ID_UNIQUE = 0x4000


class UnsafeSelection(ValueError):
    pass


@contextmanager
def directory(path, parent=None):
    fd = os.open(path, DIR, dir_fd=parent)
    try:
        yield fd
    finally:
        os.close(fd)


def syscall(function, *args):
    result = function(*args)
    if result == -1:
        number = ctypes.get_errno()
        raise OSError(number, os.strerror(number))
    return result


def host_namespace():
    # systemd gives the worker its own mounts and filesystem root.
    with open("/proc/1/ns/mnt", "rb", buffering=0) as namespace, directory("/proc/1/root/.") as root:
        if not os.path.samestat(os.fstat(namespace.fileno()), os.stat("/proc/self/ns/mnt")):
            os.setns(namespace.fileno(), os.CLONE_NEWNS)
        os.fchdir(root)
        os.chroot(".")
        os.chdir("/")


def mounted(pid="self", *, options=False):
    result = {}
    with open(f"/proc/{pid}/mountinfo", "rb") as stream:
        for line in stream:
            fields = line.split()
            raw = re.sub(rb"\\([0-7]{3})", lambda m: bytes([int(m[1], 8)]), fields[4])
            path = Path(os.fsdecode(raw))
            result[int(fields[0])] = (path, set(fields[5].split(b","))) if options else path
    return result


def mount_id(fd):
    with open(f"/proc/self/fdinfo/{fd}", encoding="ascii") as stream:
        for line in stream:
            if line.startswith("mnt_id:"):
                return int(line.split()[1])
    raise OSError("Mount identity is unavailable.")


def mount_identity(fd):
    # Linux statx has a fixed 256-byte ABI. The result mask is at offset 0
    # and stx_mnt_id at 144. The unique ID is never recycled during this boot.
    info = ctypes.create_string_buffer(256)
    syscall(LIBC.statx, fd, b"", AT_EMPTY_PATH, STATX_MNT_ID_UNIQUE, ctypes.byref(info))
    if not ctypes.c_uint32.from_buffer(info).value & STATX_MNT_ID_UNIQUE:
        raise OSError("The kernel does not provide unique mount IDs.")
    return [mount_id(fd), ctypes.c_uint64.from_buffer(info, 144).value]


def write_state(path, data):
    with tempfile.NamedTemporaryFile(mode="w", dir=CONTROL, delete=False) as stream:
        temporary = Path(stream.name)
        try:
            json.dump(data, stream)
            stream.flush()
            temporary.replace(path)
        finally:
            temporary.unlink(missing_ok=True)


def read_state(path, default):
    try:
        return json.loads(path.read_bytes())
    except FileNotFoundError:
        return default


def private_dir(path, mode):
    path.mkdir(mode=mode, exist_ok=True)
    details = path.lstat()
    allowed = {mode}
    if path.parent == ROOT and path != CONTROL:
        allowed.add(0o750)
    if not stat.S_ISDIR(details.st_mode) or details.st_uid != 0 or stat.S_IMODE(details.st_mode) not in allowed:
        raise OSError("A mount control directory has unsafe ownership or permissions.")


def prepare_runtime():
    private_dir(ROOT, 0o711)
    private_dir(CONTROL, 0o700)
    marker = CONTROL / "private-root.json"
    with directory(ROOT) as root:
        current = mount_identity(root)
    if read_state(marker, None) == current:
        return
    at_root = [number for number, path in mounted().items() if path == ROOT]
    if not at_root:
        subprocess.run(["/usr/bin/mount", "--bind", "--", ROOT, ROOT], check=True)
    # Publish project views only into this host namespace. In particular,
    # mounting the configuration mask must never propagate back to the vault.
    subprocess.run(["/usr/bin/mount", "--make-private", "--", ROOT], check=True)
    with directory(ROOT) as root:
        write_state(marker, mount_identity(root))


def pin(path, fd, parent_fd, pins):
    key = str(path)
    if key in pins:
        if mount_identity(fd) != pins[key]:
            raise UnsafeSelection("The selected source mount changed.")
        return
    if mount_id(fd) != mount_id(parent_fd):
        raise UnsafeSelection("The selection crosses an unmanaged mount.")
    tree = syscall(LIBC.open_tree, fd, b"", OPEN_TREE_CLONE | AT_EMPTY_PATH | os.O_CLOEXEC)
    try:
        # Give the pin its own propagation group when the shared host parent
        # publishes it. A peer of the original filesystem could propagate
        # descendant pins back into the covered tree beneath this mount.
        attributes = (ctypes.c_uint64 * 4)(0, 0, MS_PRIVATE, 0)
        syscall(LIBC.mount_setattr, tree, b"", AT_EMPTY_PATH, ctypes.byref(attributes), ctypes.sizeof(attributes))
        # Record the detached mount before publishing it. After an interruption,
        # garbage collection distinguishes it from unrelated administrator mounts.
        pins[key] = mount_identity(tree)
        write_state(PINS, pins)
        syscall(LIBC.move_mount, tree, b"", fd, b"", MOVE_MOUNT_F_EMPTY_PATH | MOVE_MOUNT_T_EMPTY_PATH)
        with directory(path.name, parent_fd) as visible:
            if mount_identity(visible) != pins[key] or not os.path.samestat(os.fstat(visible), os.fstat(fd)):
                raise UnsafeSelection("The selected directory moved.")
    finally:
        os.close(tree)


def selected_sources(policy):
    selections = {}
    if policy["folder"]:
        selections["notes"] = (policy["folder"], policy["access"] == "write")
    for reference in policy["references"]:
        selections["references/" + reference.rsplit("/", 1)[-1]] = (reference, False)
    if policy["full_vault"]:
        selections["vault"] = ("", False)
    return selections


def required_pins(selections):
    paths = {VAULT}
    for folder, _ in selections.values():
        current = VAULT
        for part in Path(folder).parts:
            current /= part
            paths.add(current)
    if "vault" in selections:
        paths.add(VAULT / ".obsidian")
    return sorted(paths, key=lambda path: (len(path.parts), str(path)))


@contextmanager
def pinned_directory(path, pins):
    current = VAULT.parent
    with ExitStack() as stack:
        fd = stack.enter_context(directory(current))
        for component in path.relative_to(current).parts:
            current /= component
            fd = stack.enter_context(directory(component, fd))
            if pins.get(str(current)) != mount_identity(fd):
                raise UnsafeSelection("The selected source mount changed.")
        yield fd


def ensure_sources(paths, pins, sync):
    all_mounts = mounted()
    for number, path in all_mounts.items():
        if path.is_relative_to(VAULT) and pins.get(str(path), [None])[0] != number:
            raise UnsafeSelection("The vault contains an unmanaged mount.")
    state = VAULT.parent.stat(follow_symlinks=False)
    if state.st_uid != sync.pw_uid or stat.S_IMODE(state.st_mode) != 0o700:
        raise UnsafeSelection("The Sync state directory is not private.")
    # Install each ancestor first. Its directory entry then stays fixed while
    # the next component is opened with O_NOFOLLOW and checked by mount ID.
    for path in paths:
        with pinned_directory(path.parent, pins) as parent:
            if path == VAULT / ".obsidian":
                try:
                    os.mkdir(path.name, 0o700, dir_fd=parent)
                except FileExistsError:
                    pass
                else:
                    with directory(path.name, parent) as new:
                        os.fchown(new, sync.pw_uid, sync.pw_gid)
            try:
                with directory(path.name, parent) as source:
                    if os.fstat(source).st_uid != sync.pw_uid:
                        raise UnsafeSelection("The selected directory has an unexpected owner.")
                    pin(path, source, parent, pins)
            except OSError as error:
                if error.errno in (errno.ENOENT, errno.ENOTDIR, errno.ELOOP):
                    raise UnsafeSelection("The selected directory is unavailable.") from error
                raise


def sync_sees_pins(paths):
    # Rename protection is local to the caller's mount namespace. systemd can
    # give the Sync client a different view of mounts created on the host.
    cgroup = Path("/sys/fs/cgroup/system.slice/codex-manager-obsidian-sync.service/cgroup.procs")
    try:
        processes = cgroup.read_text(encoding="ascii").split()
    except FileNotFoundError:
        return False
    namespaces = set()
    for pid in processes:
        if not pid.isdecimal():
            return False
        try:
            namespace = os.stat(f"/proc/{pid}/ns/mnt").st_ino
            if namespace in namespaces:
                continue
            visible = set(mounted(pid).values())
            if not all(path in visible for path in paths):
                return False
            root = Path(f"/proc/{pid}/root")
            if not all(os.path.samestat(path.stat(), (root / path.relative_to("/")).stat()) for path in paths):
                return False
            namespaces.add(namespace)
        except FileNotFoundError:
            if Path(f"/proc/{pid}").exists():
                return False
    return bool(namespaces)


def release_unused(pins):
    wanted = set()
    for receipt in CONTROL.glob("*.project"):
        wanted.update(read_state(receipt, {})["pins"])
    unused = set(pins) - wanted
    if not unused:
        return
    locations = mounted()
    for name in sorted(unused, key=lambda p: -len(Path(p).parts)):
        identity = pins[name]
        number = identity[0]
        if number in locations:
            path = locations[number]
            with directory(path) as target:
                if mount_id(target) != number:
                    raise OSError("A managed source mount is covered.")
                if mount_identity(target) == identity:
                    if any(path in location.parents for location in locations.values()):
                        raise OSError("A managed source mount still has nested mounts.")
                    # Source files can stay open in the Sync process. The
                    # journal proves this is our pin, even after an interrupted
                    # attach followed by reuse of its legacy mountinfo ID.
                    syscall(LIBC.umount2, os.fsencode(f"/proc/self/fd/{target}"), MNT_DETACH)
                    del locations[number]
        del pins[name]
        write_state(PINS, pins)


def reap_project(uid):
    deadline = time.monotonic() + 5
    while True:
        live = False
        for process in Path("/proc").iterdir():
            if not process.name.isdecimal():
                continue
            try:
                handle = os.pidfd_open(int(process.name))
            except ProcessLookupError:
                continue
            try:
                fields = dict(line.split(":", 1) for line in (process / "status").read_text().splitlines()
                              if ":" in line)
                if str(uid) in fields["Uid"].split() and fields["State"].strip().split()[0] != "Z":
                    signal.pidfd_send_signal(handle, signal.SIGKILL)
                    live = True
            except (FileNotFoundError, ProcessLookupError):
                pass
            finally:
                os.close(handle)
        if not live:
            return
        if time.monotonic() >= deadline:
            raise OSError("Project processes have not stopped.")
        time.sleep(0.05)


def view_mount(source, dest, writable, sync, account, pins):
    options = [
        "rw" if writable else "ro", "nodev", "nosuid", "noexec", "nosymfollow",
        f"X-mount.idmap=u:{sync.pw_uid}:{account.pw_uid}:1 g:{sync.pw_gid}:{account.pw_gid}:1",
    ]
    with pinned_directory(source, pins) as fd:
        subprocess.run([
            "/usr/bin/mount", "--no-canonicalize", "--internal-only", "--bind", "-o", ",".join(options),
            "--", f"/proc/self/fd/{fd}", dest,
        ], pass_fds=(fd,), check=True)
    subprocess.run(["/usr/bin/mount", "--make-private", "--", dest], check=True)


def workspace_links(workspace, gate, wanted):
    for name in ("notes", "references", "vault"):
        link = workspace / name
        expected = gate / name
        if link.is_symlink():
            if link.readlink() != expected:
                raise OSError("The workspace contains a conflicting link.")
            if name not in wanted:
                link.unlink()
        elif os.path.lexists(link):
            raise OSError("The workspace contains a conflicting entry.")
        elif name in wanted:
            link.symlink_to(expected, target_is_directory=True)


def close_views(workspace, gate, receipt, uid, pins):
    # A gate with a named ACL keeps the entry but masks it when chmod removes
    # group permissions. Existing file descriptors also require process teardown.
    gate.chmod(0o700)
    state = read_state(receipt, None)
    views = [p for p in mounted().values() if gate in p.parents]
    if (state and state.get("policy") is not None) or (state is None and views):
        reap_project(uid)
    for path in sorted(views, key=lambda p: -len(p.parts)):
        syscall(LIBC.umount2, os.fsencode(path), UMOUNT_NOFOLLOW)
    workspace_links(workspace, gate, set())
    references = gate / "references"
    if references.exists():
        for path in references.iterdir():
            path.rmdir()
        references.rmdir()
    for name in ("vault", "notes"):
        path = gate / name
        if path.exists():
            path.rmdir()
    receipt.unlink(missing_ok=True)
    release_unused(pins)


def visible_mount(path, number):
    try:
        with directory(path) as fd:
            return (mount_identity(fd) if isinstance(number, list) else mount_id(fd)) == number
    except (FileNotFoundError, NotADirectoryError):
        return False


def mask_configuration(gate, pins):
    mask = CONTROL / "empty"
    private_dir(mask, 0o700)
    destination = gate / "vault/.obsidian"
    with directory(destination) as target, pinned_directory(VAULT / ".obsidian", pins) as source:
        if not os.path.samestat(os.fstat(source), os.fstat(target)):
            raise UnsafeSelection("The vault configuration directory changed.")
        with directory(mask) as empty:
            if os.listdir(empty):
                raise OSError("The configuration mask directory contains entries.")
            tree = syscall(LIBC.open_tree, empty, b"", OPEN_TREE_CLONE | AT_EMPTY_PATH | os.O_CLOEXEC)
            try:
                attributes = (ctypes.c_uint64 * 4)(MASK_ATTRIBUTES, 0, MS_PRIVATE, 0)
                syscall(LIBC.mount_setattr, tree, b"", AT_EMPTY_PATH, ctypes.byref(attributes), ctypes.sizeof(attributes))
                syscall(LIBC.move_mount, tree, b"", target, b"", MOVE_MOUNT_F_EMPTY_PATH | MOVE_MOUNT_T_EMPTY_PATH)
                with directory(destination) as visible:
                    if mount_identity(visible) != mount_identity(tree) or not os.path.samestat(os.fstat(visible), os.fstat(empty)):
                        raise OSError("The vault configuration mask changed.")
            finally:
                os.close(tree)


def check_views(selections, gate, account):
    locations = mounted(options=True)
    expected = {gate / alias: writable for alias, (_, writable) in selections.items()}
    mask = gate / "vault/.obsidian"
    if "vault" in selections:
        expected[mask] = False
    views = {}
    for number, (path, options) in locations.items():
        if gate not in path.parents:
            continue
        if path not in expected or str(path) in views:
            raise OSError("The project has an unexpected mount.")
        flags = {b"nosuid", b"nodev", b"noexec", b"nosymfollow", b"rw" if expected[path] else b"ro"}
        owner = 0 if path == mask else account.pw_uid
        if not flags <= options or not visible_mount(path, number) or path.stat().st_uid != owner:
            raise OSError("The mount permissions differ from the selected access.")
        views[str(path)] = number
    if set(views) != set(map(str, expected)):
        raise OSError("A selected mount is missing.")
    return views


def applied(state, policy, gate, workspace, pins):
    if not state or state.get("policy") != policy or stat.S_IMODE(gate.stat().st_mode) != 0o750:
        return False
    if any(not visible_mount(path, number) for path, number in state["mounts"].items()):
        return False
    if any(not visible_mount(path, pins.get(path)) for path in state["pins"]):
        return False
    links = {path.split("/")[0] for path in selected_sources(policy)}
    return all((workspace / name).is_symlink() and (workspace / name).readlink() == gate / name for name in links)


def apply(workspace, project_id, stream):
    os.umask(0o022)
    account = pwd.getpwnam("cm-" + project_id.hex[:24])
    if (account.pw_uid == 0 or account.pw_gid == 0 or account.pw_dir != str(workspace)
            or account.pw_gecos != f"Codex Manager project {project_id}"
            or account.pw_shell != "/usr/sbin/nologin"):
        raise OSError("The workspace identity is invalid.")
    if any(user.pw_uid == account.pw_uid and user.pw_name != account.pw_name for user in pwd.getpwall()):
        raise OSError("Another account uses the project UID.")
    sync = None
    try:
        sync = pwd.getpwnam("codex-manager-sync")
    except KeyError:
        pass
    if sync and (sync.pw_uid in (0, account.pw_uid) or sync.pw_gid in (0, account.pw_gid)):
        raise OSError("The Sync identity is invalid.")
    try:
        raw = stream.read(32769)
        policy = json.loads(raw) if len(raw) <= 32768 else None
    except (ValueError, RecursionError):
        policy = None
    valid = valid_policy(policy)
    requested = valid and grants_access(policy)
    healthy = requested and sync is not None and read_report().state == "In sync"
    gate = ROOT / project_id.hex
    receipt = CONTROL / (project_id.hex + ".project")
    if not healthy and not ROOT.exists():
        workspace_links(workspace, gate, set())
        if not valid:
            return 5
        return 6 if requested else 0
    prepare_runtime()
    private_dir(gate, 0o700)
    pins = read_state(PINS, {})
    existing = read_state(receipt, None)
    if healthy:
        try:
            if applied(existing, policy, gate, workspace, pins) and sync_sees_pins(list(map(Path, existing["pins"]))):
                return 0
        except OSError:
            # Close the gate before retrying a mount inspection that failed.
            pass
    if existing is None and not healthy and stat.S_IMODE(gate.stat().st_mode) == 0o700:
        # The workspace links can survive a reboot. The mounts and receipts
        # live in /run and always start from a clean state after boot.
        workspace_links(workspace, gate, set())
        release_unused(pins)
        if not valid:
            return 5
        return 6 if requested else 0
    close_views(workspace, gate, receipt, account.pw_uid, pins)
    if not valid:
        return 5
    if not requested:
        return 0
    if not healthy:
        return 6
    # A namespace that inherited an old view must never gain access again when
    # the next policy opens. The new ACL applies to a fresh directory inode.
    gate.rmdir()
    private_dir(gate, 0o700)
    selections = selected_sources(policy)
    paths = required_pins(selections)
    state = {"pins": list(map(str, paths)), "mounts": {}, "policy": None}
    write_state(receipt, state)
    try:
        ensure_sources(paths, pins, sync)
        if not sync_sees_pins(paths):
            raise OSError("Source pins are missing from the Sync service mount namespace.")
        for alias, (folder, writable) in selections.items():
            destination = gate / alias
            destination.mkdir(mode=0o755, parents=True)
            view_mount(VAULT / folder, destination, writable, sync, account, pins)
        if policy["full_vault"]:
            mask_configuration(gate, pins)
        state["mounts"] = check_views(selections, gate, account)
        if any(not visible_mount(path, pins[str(path)]) for path in paths):
            raise UnsafeSelection("A selected source directory moved.")
        workspace_links(workspace, gate, {alias.split("/")[0] for alias in selections})
        if read_report().state != "In sync":
            close_views(workspace, gate, receipt, account.pw_uid, pins)
            return 6
        state["policy"] = policy
        write_state(receipt, state)
        subprocess.run(["/usr/bin/setfacl", "-m", f"u:{account.pw_uid}:r-x,m::r-x", str(gate)], check=True)
        return 0
    except Exception as error:
        close_views(workspace, gate, receipt, account.pw_uid, pins)
        if isinstance(error, UnsafeSelection):
            return 5
        raise
