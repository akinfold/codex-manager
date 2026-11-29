"""Clone into a protected worker directory without reading user Git settings."""

import ctypes
import os
from pathlib import Path
import shutil
import signal
import subprocess
import tempfile

from .github_app import GithubCheckoutError


_GIT = "/usr/bin/git"


def _environment(home, helper, token_fd):
    return {
        "PATH": "/usr/bin:/bin", "HOME": str(home), "XDG_CONFIG_HOME": str(home),
        "LANG": "C", "LC_ALL": "C", "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_SYSTEM": "/dev/null", "GIT_CONFIG_GLOBAL": "/dev/null",
        "GIT_TERMINAL_PROMPT": "0", "GIT_ASKPASS": str(helper),
        "GIT_TOKEN_FD": str(token_fd), "GIT_ALLOW_PROTOCOL": "https",
        "GIT_ATTR_NOSYSTEM": "1", "GIT_LFS_SKIP_SMUDGE": "1",
    }


def _command():
    return [
        _GIT, "-c", "core.hooksPath=/dev/null", "-c", "credential.helper=",
        "-c", "credential.useHttpPath=true", "-c", "http.followRedirects=false",
        "-c", "protocol.allow=never", "-c", "protocol.https.allow=always",
        "-c", "submodule.recurse=false", "-c", "core.attributesFile=/dev/null",
        "-c", "gc.auto=0", "-c", "maintenance.auto=false",
    ]


def _run(arguments, env, token_fd, cwd):
    process = None
    try:
        process = subprocess.Popen(
            _command() + arguments, env=env, cwd=cwd, stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            pass_fds=(token_fd,), start_new_session=True,
        )
        if process.wait(timeout=300) != 0:
            raise GithubCheckoutError()
    except subprocess.TimeoutExpired:
        # Kill the transport helper too, so credentials cannot outlive the operation.
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        process.wait()
        raise GithubCheckoutError() from None
    except (OSError, subprocess.SubprocessError):
        raise GithubCheckoutError() from None


def _publish(stage_fd, root_fd, name):
    # Linux RENAME_NOREPLACE prevents a racing destination from being overwritten.
    libc = ctypes.CDLL(None, use_errno=True)
    rename = getattr(libc, "renameat2", None)
    if rename is None:
        raise GithubCheckoutError()
    rename.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint]
    rename.restype = ctypes.c_int
    if rename(stage_fd, b"repository", root_fd, os.fsencode(name), 1) != 0:
        raise GithubCheckoutError()


def clone(full_name, token, destination, staging_root):
    """Publish a new checkout under a configured worker-only Linux directory.

    The root must be owned by this service account and deny group/other access.
    It must have no symlink components. Existing destinations are never changed.
    """
    root_fd = None
    stage = None
    read_fd = None
    write_fd = None
    try:
        root = Path(staging_root)
        target = Path(destination)
        if (not root.is_absolute() or root.resolve(strict=True) != root
                or target.parent != root or target.name in ("", ".", "..")
                or target.is_symlink() or target.exists()):
            raise GithubCheckoutError()
        root_fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        info = os.fstat(root_fd)
        if info.st_uid != os.geteuid() or info.st_mode & 0o077:
            raise GithubCheckoutError()
        stage = Path(tempfile.mkdtemp(prefix=".github-clone-", dir=root))
        home = stage / "home"
        home.mkdir(mode=0o700)
        template = stage / "template"
        template.mkdir(mode=0o700)
        helper = stage / "askpass"
        helper.write_text(
            '#!/bin/sh\ncase "$1" in\n*Username*) printf "%s\\n" x-access-token;;\n'
            '*Password*) /bin/cat "/dev/fd/$GIT_TOKEN_FD";;\n*) exit 1;;\nesac\n'
        )
        helper.chmod(0o700)
        read_fd, write_fd = os.pipe()
        credential = token.encode("ascii") + b"\n"
        if len(credential) > 4096:
            raise GithubCheckoutError()
        os.write(write_fd, credential)
        os.close(write_fd)
        write_fd = None
        env = _environment(home, helper, read_fd)
        _run([
            "clone", "--no-checkout", "--no-local", "--no-recurse-submodules",
            "--template=" + str(template), "--", "https://github.com/" + full_name + ".git",
            str(stage / "repository"),
        ], env, read_fd, home)
        _run(["-C", str(stage / "repository"), "checkout", "--force", "HEAD", "--"],
             env, read_fd, home)
        stage_fd = os.open(stage, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            _publish(stage_fd, root_fd, target.name)
        finally:
            os.close(stage_fd)
        return target
    except (OSError, ValueError):
        raise GithubCheckoutError() from None
    finally:
        for fd in (read_fd, write_fd, root_fd):
            if fd is not None:
                os.close(fd)
        if stage is not None:
            shutil.rmtree(stage, ignore_errors=True)
