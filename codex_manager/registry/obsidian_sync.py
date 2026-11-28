import json
import os
import stat
import subprocess
import tempfile
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import NamedTuple

RUNTIME_DIRECTORY = Path("/run/codex-manager-sync")
SYNC_COMMAND = (
    "/opt/obsidian-headless/bin/ob", "sync",
    "--path", "/var/lib/codex-manager-sync/vault",
)
SYNC_INTERVAL = 60
SYNC_TIMEOUT = 120
MAX_REPORT_AGE = 300


class SyncReport(NamedTuple):
    state: str
    last_success: datetime | None = None


def read_report():
    try:
        fd = os.open(RUNTIME_DIRECTORY / "status.json", os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, "rb") as stream:
            if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
                return SyncReport("Verification required")
            report = json.loads(stream.read(256))
        if not isinstance(report, dict) or type(report.get("healthy")) is not bool:
            return SyncReport("Verification required")
        stamp = report.get("last_success")
        now = time.time()
        if type(stamp) is not int or not 0 < stamp <= now:
            return SyncReport("Verification required")
        last_success = datetime.fromtimestamp(stamp, UTC)
    except FileNotFoundError:
        state = "Verification required" if RUNTIME_DIRECTORY.is_dir() else "Disconnected"
        return SyncReport(state)
    except (OSError, ValueError, OverflowError):
        return SyncReport("Verification required")
    state = "In sync" if report["healthy"] and now - stamp <= MAX_REPORT_AGE else "Verification required"
    return SyncReport(state, last_success)


def sync_once():
    try:
        result = subprocess.run(
            SYNC_COMMAND, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL, timeout=SYNC_TIMEOUT, check=False,
        )
    except subprocess.TimeoutExpired:
        print("Obsidian Sync timed out.", flush=True)
        return False
    except OSError:
        print("Obsidian Headless could not start.", flush=True)
        return False
    if result.returncode != 0:
        print("Obsidian Headless exited with status %d." % result.returncode, flush=True)
        return False
    return True


def publish_report(healthy, last_success):
    with tempfile.NamedTemporaryFile(mode="w", dir=RUNTIME_DIRECTORY, delete=False, encoding="ascii") as report:
        pending = Path(report.name)
        try:
            json.dump({"healthy": healthy, "last_success": last_success}, report)
            report.flush()
            os.fchmod(report.fileno(), 0o644)
            pending.replace(RUNTIME_DIRECTORY / "status.json")
        finally:
            pending.unlink(missing_ok=True)


def main():
    last_success = None
    while True:
        healthy = sync_once()
        if healthy:
            last_success = int(time.time())
        publish_report(healthy, last_success)
        time.sleep(SYNC_INTERVAL)


if __name__ == "__main__":
    main()
