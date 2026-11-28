import os
import stat
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass

from django.conf import settings

from .system_helper import MAX_DEPTH, MAX_ENTRIES, directory, file_fingerprint, mount_id

ROOT_ENTRIES = {"AGENTS.md", "repos", "assets"}


@dataclass
class Entry:
    name: str
    path: str
    kind: str
    target: str = ""


def _components(path):
    if not path:
        return []
    parts = path.split("/")
    if (
        len(path) > 4096 or len(parts) > MAX_DEPTH
        or parts[0] not in ROOT_ENTRIES
        or any(part in {"", ".", ".."} for part in parts)
        or any(ord(c) < 32 or ord(c) == 127 or c == "\\" for c in path)
    ):
        raise FileNotFoundError
    return parts


@contextmanager
def _open_directory(project, parts):
    with ExitStack() as stack:
        root = stack.enter_context(directory(settings.PROJECTS_DIR))
        base_mount = mount_id(root)
        fd = stack.enter_context(directory(project.slug, dir_fd=root))
        if mount_id(fd) != base_mount:
            raise FileNotFoundError
        for part in parts:
            fd = stack.enter_context(directory(part, dir_fd=fd))
            if mount_id(fd) != base_mount:
                raise FileNotFoundError
        yield fd


def _entry(fd, parts, name):
    path = "/".join([*parts, name])
    if any(ord(c) < 32 or ord(c) == 127 or 0xD800 <= ord(c) <= 0xDFFF for c in name) or "\\" in name:
        return None
    try:
        details = os.stat(name, dir_fd=fd, follow_symlinks=False)
        if stat.S_ISLNK(details.st_mode):
            target = os.readlink(name, dir_fd=fd)
            if (
                target.startswith("/") or ".." in target.split("/")
                or any(ord(c) < 32 or ord(c) == 127 or 0xD800 <= ord(c) <= 0xDFFF for c in target)
            ):
                target = "Outside this folder"
            return Entry(name, path, "link", target)
        if stat.S_ISDIR(details.st_mode):
            return Entry(name, path, "folder")
        if stat.S_ISREG(details.st_mode) and details.st_nlink == 1:
            return Entry(name, path, "file")
        return Entry(name, path, "unavailable")
    except FileNotFoundError:
        return None


def list_entries(project, path):
    parts = _components(path)
    with _open_directory(project, parts) as fd:
        with os.scandir(fd) as items:
            entries = []
            for index, item in enumerate(items):
                if index == MAX_ENTRIES:
                    raise OSError("The directory has too many entries.")
                if parts or item.name in ROOT_ENTRIES:
                    entry = _entry(fd, parts, item.name)
                    if entry is not None:
                        entries.append(entry)
    return sorted(entries, key=lambda item: (item.kind != "folder", item.name.casefold(), item.name))


def open_download(project, path):
    parts = _components(path)
    if not parts:
        raise FileNotFoundError
    with _open_directory(project, parts[:-1]) as fd:
        handle = os.open(
            parts[-1], os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK,
            dir_fd=fd,
        )
        try:
            details = os.fstat(handle)
            if (
                not stat.S_ISREG(details.st_mode) or details.st_nlink != 1
                or mount_id(handle) != mount_id(fd)
            ):
                raise FileNotFoundError
            return os.fdopen(handle, "rb"), parts[-1]
        except BaseException:
            os.close(handle)
            raise


def asset_snapshot(project):
    with _open_directory(project, ["assets"]) as fd:
        names, fingerprint = file_fingerprint(fd)
    safe_names = [os.fsencode(name).decode("utf-8", "replace") for name in names]
    return safe_names, fingerprint
