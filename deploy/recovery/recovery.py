#!/usr/bin/python3
"""Create encrypted offline snapshots and restore them under an operator hold."""

import argparse
import contextlib
import fcntl
import grp
import json
import os
from pathlib import Path, PurePosixPath
import pwd
import re
import secrets
import sqlite3
import stat
import subprocess
import sys
import tarfile
import tempfile

MAGIC = b"CMRECOVERY1\0"
HOLD = Path("/var/lib/codex-manager-recovery/hold.json")
MANIFEST = "codex-manager-recovery-manifest.json"
CHUNK = 1024 * 1024
REVIEWS = {"old_host_fenced", "jobs", "browser_and_dispatch", "vm_resources",
           "models_and_codex", "integrations_and_credentials", "paths_and_owners",
           "service_configuration", "vault_and_git"}


class RecoveryError(Exception):
    pass


def fail(message):
    raise RecoveryError(message)


def run(args, **kwargs):
    return subprocess.run(args, check=True, **kwargs)


def private_file(path):
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o077:
        fail("Expected a private regular file owned by the current operator: " + str(path))


def write_json(path, value):
    temporary = path.with_name("." + path.name + ".tmp-" + secrets.token_hex(8))
    try:
        with temporary.open("x", encoding="utf-8") as handle:
            os.chmod(temporary, 0o600)
            json.dump(value, handle, indent=2, sort_keys=True)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.link(temporary, path)
        sync_directory(path.parent)
    finally:
        temporary.unlink(missing_ok=True)


def sync_directory(path):
    descriptor = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def within(path, root):
    return path == root or root in path.parents


def config_read(path):
    private_file(path)
    config = json.loads(path.read_text())
    roots = config.get("roots", [])
    required = {"registry", "projects", "codex", "browser", "vault", "configuration"}
    if not roots or not required <= {item.get("kind") for item in roots}:
        fail("Configure registry, projects, codex, browser, vault, and configuration roots.")
    paths = []
    for item in roots:
        raw = item["path"]
        p = Path(raw)
        if not p.is_absolute() or str(p) != raw or ".." in p.parts or len(p.parts) < 3:
            fail("Each root must be a normalized absolute application path.")
        if within(HOLD, p) or within(p, HOLD.parent):
            fail("The recovery control directory cannot be archived.")
        if any(within(p, old) or within(old, p) for old in paths):
            fail("Recovery roots must not overlap.")
        paths.append(p)
    if not config.get("units") or any(not isinstance(u, str) or not re.fullmatch(r"[A-Za-z0-9_.@:-]+\.(?:service|socket|timer)", u) for u in config["units"]):
        fail("List every concrete Codex Manager unit, socket, timer, and daemon instance.")
    if not config.get("registry_database") or not any(within(Path(config["registry_database"]), p) for p in paths):
        fail("The registry database must belong to a configured root.")
    if config.get("broker_database") and not any(within(Path(config["broker_database"]), p) for p in paths):
        fail("The broker database must belong to a configured root.")
    return config


def package_version():
    return run(["dpkg-query", "-W", "-f=${Version}", "codex-manager"], capture_output=True, text=True).stdout.strip()


def check_paths(roots):
    for raw in roots:
        path = Path(raw)
        for parent in (path, *path.parents):
            if parent.is_symlink():
                fail("A root or parent is a symlink: " + str(parent))


def control_directory():
    check_paths([str(HOLD.parent)])
    HOLD.parent.mkdir(mode=0o755, parents=True, exist_ok=True)
    if HOLD.parent.stat().st_uid != 0:
        fail("The recovery control directory must belong to root.")
    os.chmod(HOLD.parent, 0o755)


def quiescent(config):
    for unit in config["units"]:
        result = subprocess.run(["systemctl", "show", "--property=ActiveState", "--value", unit], capture_output=True, text=True)
        if result.returncode or result.stdout.strip() not in {"inactive", "failed"}:
            fail("Stop the configured unit before continuing: " + unit)
    identities = {p.pw_uid for p in pwd.getpwall() if p.pw_name.startswith(("codex-manager-", "cm-"))}
    identities.update(pwd.getpwnam(name).pw_uid for name in config.get("extra_accounts", []))
    identities.discard(0)
    roots = [Path(item["path"]) for item in config["roots"]]
    for proc in Path("/proc").iterdir():
        if not proc.name.isdigit() or int(proc.name) == os.getpid():
            continue
        try:
            if proc.stat().st_uid in identities:
                fail("A service or project account still has a process: " + proc.name)
            for fd in (proc / "fd").iterdir():
                try:
                    target = Path(os.readlink(fd))
                    if any(within(target, root) for root in roots):
                        fail("A process still has a recovery source open: " + proc.name)
                except FileNotFoundError:
                    pass
        except (FileNotFoundError, ProcessLookupError):
            pass


def sqlite_check(path):
    with contextlib.closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
        if db.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
            fail("SQLite integrity check failed: " + str(path))


def inventory(config):
    uids, gids = set(), set()
    databases = []
    mounts = [Path(line.split()[4].replace("\\040", " ")) for line in Path("/proc/self/mountinfo").read_text().splitlines()]
    for item in config["roots"]:
        root = Path(item["path"])
        if not root.is_dir():
            fail("Every configured recovery root must exist as a directory: " + str(root))
        if any(mount != root and within(mount, root) for mount in mounts):
            fail("Unmount nested projections and filesystems before backup: " + str(root))
        with subprocess.Popen(["getfacl", "--recursive", "--numeric", "--absolute-names", str(root)],
                              stdout=subprocess.PIPE, text=True) as acl:
            for line in acl.stdout:
                parts = line.strip().removeprefix("default:").split(":")
                if len(parts) == 3 and parts[1].isdigit():
                    (uids if parts[0] == "user" else gids).add(int(parts[1]))
            if acl.wait():
                fail("Cannot inventory source ACL identities.")
        for directory, dirs, files in os.walk(root, followlinks=False):
            for path in [Path(directory), *(Path(directory) / n for n in dirs + files)]:
                info = path.lstat()
                uids.add(info.st_uid)
                gids.add(info.st_gid)
                if stat.S_ISREG(info.st_mode):
                    with path.open("rb") as handle:
                        if handle.read(16) == b"SQLite format 3\0":
                            sqlite_check(path)
                            databases.append(str(path))
                elif not (stat.S_ISDIR(info.st_mode) or stat.S_ISLNK(info.st_mode)):
                    fail("Remove transient sockets or special files before backup: " + str(path))
    accounts = []
    for account in pwd.getpwall():
        if account.pw_uid in uids or account.pw_name.startswith(("codex-manager-", "cm-")) or account.pw_name in config.get("extra_accounts", []):
            groups = sorted(os.getgrouplist(account.pw_name, account.pw_gid))
            gids.update(groups)
            accounts.append(dict(name=account.pw_name, uid=account.pw_uid, gid=account.pw_gid,
                                 home=account.pw_dir, shell=account.pw_shell, gecos=account.pw_gecos, groups=groups))
    if uids - {a["uid"] for a in accounts}:
        fail("A source file has an owner absent from the account database.")
    groups = [dict(name=grp.getgrgid(gid).gr_name, gid=gid) for gid in sorted(gids)]
    return dict(format=1, package_version=package_version(), roots=config["roots"],
                units=config["units"], accounts=accounts, groups=groups,
                databases=sorted(set(databases)), registry_database=config["registry_database"],
                broker_database=config.get("broker_database"), snapshot_id=secrets.token_hex(16))


def crypt(source, destination, key_path, decrypt=False):
    from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
    private_file(key_path)
    key = key_path.read_bytes()
    if len(key) != 32:
        fail("The external recovery key must contain exactly 32 random bytes.")
    with source.open("rb") as inp, destination.open("xb") as out:
        os.chmod(destination, 0o600)
        if decrypt:
            header = inp.read(len(MAGIC) + 12)
            if len(header) != len(MAGIC) + 12 or not header.startswith(MAGIC):
                fail("Not a supported encrypted recovery archive.")
            size = source.stat().st_size - len(header) - 16
            if size < 0:
                fail("Truncated recovery archive.")
            inp.seek(-16, 2)
            cipher = Cipher(algorithms.AES(key), modes.GCM(header[-12:], inp.read(16))).decryptor()
            inp.seek(len(header))
        else:
            header = MAGIC + secrets.token_bytes(12)
            cipher = Cipher(algorithms.AES(key), modes.GCM(header[-12:])).encryptor()
            out.write(header)
            size = source.stat().st_size
        cipher.authenticate_additional_data(header)
        while size:
            chunk = inp.read(min(size, CHUNK))
            if not chunk:
                fail("Archive changed during encryption or decryption.")
            out.write(cipher.update(chunk))
            size -= len(chunk)
        out.write(cipher.finalize())
        if not decrypt:
            out.write(cipher.tag)
        out.flush()
        os.fsync(out.fileno())


def validate_archive(path):
    with tarfile.open(path, "r:") as archive:
        members = archive.getmembers()
        manifests = [m for m in members if m.name == MANIFEST]
        if len(manifests) != 1 or not manifests[0].isfile() or manifests[0].size > 4 * CHUNK:
            fail("Archive manifest is missing, duplicated, or too large.")
        manifest = json.load(archive.extractfile(manifests[0]))
        if manifest.get("format") != 1:
            fail("Unsupported recovery manifest.")
        roots = [PurePosixPath(item["path"].lstrip("/")) for item in manifest["roots"]]
        if any(not str(root) or str(root) == "." or ".." in root.parts or root.is_absolute() for root in roots):
            fail("Invalid manifest root.")
        for raw in manifest.get("databases", []):
            database = PurePosixPath(raw)
            if not database.is_absolute() or ".." in database.parts or not any(within(PurePosixPath(raw.lstrip("/")), r) for r in roots):
                fail("A manifest database is outside the archived roots.")
        seen, links = set(), set()
        uids = {a["uid"] for a in manifest["accounts"]}
        gids = {g["gid"] for g in manifest["groups"]}
        for member in members:
            if member.name == MANIFEST:
                continue
            p = PurePosixPath(member.name)
            if p.is_absolute() or ".." in p.parts or member.name.rstrip("/") != str(p) or not any(within(p, root) for root in roots):
                fail("Unsafe archive path: " + member.name)
            if p in seen or member.uid not in uids or member.gid not in gids:
                fail("Duplicate path or unrecorded archive owner.")
            seen.add(p)
            if member.issym():
                links.add(p)
            elif member.islnk():
                target = PurePosixPath(member.linkname)
                if target.is_absolute() or ".." in target.parts or not any(within(target, r) for r in roots):
                    fail("Unsafe hardlink target.")
            elif not (member.isfile() or member.isdir()):
                fail("Special files are not allowed in a recovery archive.")
        if any(any(parent in links for parent in p.parents) for p in seen):
            fail("An archive member traverses a symlink.")
        for member in members:
            if member.islnk() and (PurePosixPath(member.linkname) not in seen or PurePosixPath(member.linkname) in links):
                fail("Hardlink target must be an archived regular file.")
        if not all(root in seen for root in roots):
            fail("An archive root is missing.")
        return manifest


def verify_accounts(manifest):
    for expected in manifest["groups"]:
        if grp.getgrnam(expected["name"]).gr_gid != expected["gid"]:
            fail("Group ID differs: " + expected["name"])
    for expected in manifest["accounts"]:
        actual = pwd.getpwnam(expected["name"])
        if (actual.pw_uid, actual.pw_gid, actual.pw_dir, actual.pw_shell, actual.pw_gecos) != tuple(expected[k] for k in ("uid", "gid", "home", "shell", "gecos")):
            fail("Account identity differs: " + expected["name"])
        if sorted(os.getgrouplist(actual.pw_name, actual.pw_gid)) != expected["groups"]:
            fail("Supplementary groups differ: " + expected["name"])


def quarantine(database):
    with contextlib.closing(sqlite3.connect(database)) as db, db:
        db.execute("UPDATE registry_job SET state='failed', lease_until=NULL, error='Recovery hold: review the external outcome before creating a new task.' WHERE state='running' OR (state='queued' AND kind NOT IN ('prepare','clone','notes'))")
        db.execute("UPDATE registry_browsersignin SET state='unknown' WHERE state='sending'")
        db.execute("UPDATE registry_project SET agent_vm_creation=0, state=CASE WHEN state='preparing' AND NOT EXISTS (SELECT 1 FROM registry_job WHERE project_id=registry_project.id AND kind='prepare' AND state='queued') THEN 'failed' ELSE state END")
        db.execute("UPDATE registry_testenvironment SET state='failed', error='Recovery hold: reconcile the broker and provider before retrying.' WHERE state IN ('provisioning','deleting')")
        db.execute("UPDATE registry_secretgrant SET state='revoked' WHERE state='active'")


def report(config):
    result = {}
    with contextlib.closing(sqlite3.connect(Path(config["registry_database"]).as_uri() + "?mode=ro", uri=True)) as db:
        for table, columns in (("registry_job", "id,kind,state,error"), ("registry_browsersignin", "id,state,thread_id,turn_id"), ("registry_testenvironment", "id,state,external_id,error"), ("registry_project", "id,slug,state,agent_vm_creation")):
            result[table] = db.execute("SELECT " + columns + " FROM " + table).fetchall()
    broker = config.get("broker_database")
    if broker and Path(broker).exists():
        with contextlib.closing(sqlite3.connect(Path(broker).as_uri() + "?mode=ro", uri=True)) as db:
            result["broker_resources"] = db.execute("SELECT request,project,external_id,phase,upid,expires_at FROM resources").fetchall()
    return result


def gate():
    try:
        HOLD.lstat()
    except FileNotFoundError:
        if not HOLD.parent.is_dir():
            fail("Recovery control directory is missing; bootstrap the installation first.")
        return
    fail("Recovery hold is active; operator reconciliation is required.")


def backup(args, config):
    roots = [Path(item["path"]) for item in config["roots"]]
    for external in (args.output, args.key, args.scratch):
        if any(within(external.resolve(), root.resolve()) for root in roots):
            fail("Archive, scratch space, and external key must be outside all canonical data roots.")
    check_paths([str(p) for p in roots])
    quiescent(config)
    with tempfile.TemporaryDirectory(prefix="cm-recovery-", dir=args.scratch) as temporary:
        scratch = Path(temporary)
        manifest = inventory(config)
        write_json(scratch / MANIFEST, manifest)
        archive = scratch / "plain.tar"
        run(["tar", "--create", "--file", str(archive), "--format=pax", "--acls", "--xattrs", "--sparse", "--numeric-owner", "--directory", str(scratch), MANIFEST, "--directory", "/", *[str(p).lstrip("/") for p in roots]])
        validate_archive(archive)
        quiescent(config)
        partial = args.output.with_name(args.output.name + ".partial-" + secrets.token_hex(4))
        try:
            crypt(archive, partial, args.key)
            os.link(partial, args.output)
            sync_directory(args.output.parent)
        finally:
            partial.unlink(missing_ok=True)
    print(json.dumps({"snapshot_id": manifest["snapshot_id"], "archive": str(args.output), "off_host_copy_required": True}))


def restore(args, config):
    if not args.old_host_fenced.strip():
        fail("Record how the old host was fenced before restoring.")
    quiescent(config)
    with tempfile.TemporaryDirectory(prefix="cm-restore-", dir=args.scratch) as temporary:
        archive = Path(temporary) / "plain.tar"
        crypt(args.archive, archive, args.key, decrypt=True)
        manifest = validate_archive(archive)
        if manifest["package_version"] != package_version():
            fail("Install the exact package version recorded in the archive before restore.")
        for field in ("roots", "units", "registry_database", "broker_database"):
            if manifest.get(field) != config.get(field):
                fail("Restore configuration differs from the archived " + field + ".")
        verify_accounts(manifest)
        roots = [item["path"] for item in manifest["roots"]]
        check_paths(roots)
        for root in roots:
            p = Path(root)
            if p.exists() and (not p.is_dir() or any(p.iterdir())):
                fail("Restore requires absent or empty destination roots: " + root)
        control_directory()
        if HOLD.exists():
            fail("A recovery hold already exists; investigate the previous restoration.")
        write_json(HOLD, dict(snapshot_id=manifest["snapshot_id"], old_host_fenced=args.old_host_fenced, manifest=manifest))
        # A failed extraction must retain the hold and never start services.
        run(["tar", "--extract", "--file", str(archive), "--directory", "/", "--numeric-owner", "--same-owner", "--same-permissions", "--acls", "--xattrs", "--exclude=" + MANIFEST])
        for database in manifest["databases"]:
            sqlite_check(Path(database))
        write_json(HOLD.parent / (manifest["snapshot_id"] + "-before-quarantine.json"), report(config))
        quarantine(Path(config["registry_database"]))
        print(json.dumps({"restored": manifest["snapshot_id"], "hold": str(HOLD), "services_started": False}))


def release(args, config):
    private_file(HOLD)
    private_file(args.review)
    hold = json.loads(HOLD.read_text())
    review = json.loads(args.review.read_text())
    for field in ("roots", "units", "registry_database", "broker_database"):
        if hold.get("manifest", {}).get(field) != config.get(field):
            fail("Release configuration differs from the restored " + field + ".")
    if review.get("snapshot_id") != hold["snapshot_id"] or not all(isinstance(review.get(k), str) and review[k].strip() for k in REVIEWS):
        fail("The review must match this snapshot and record evidence for every required review.")
    if not review.get("operator") or not review.get("services_to_start") or not set(review["services_to_start"]) <= set(config["units"]):
        fail("Record the operator and an explicit subset of configured services to start later.")
    if package_version() != hold["manifest"]["package_version"]:
        fail("Package changed since restore.")
    verify_accounts(hold["manifest"])
    quiescent(config)
    for database in hold["manifest"]["databases"]:
        sqlite_check(Path(database))
    status = report(config)
    if any(row[2] == "running" or (row[2] == "queued" and row[1] not in {"prepare", "clone", "notes"}) for row in status["registry_job"]) or any(row[1] == "sending" for row in status["registry_browsersignin"]):
        fail("Unreconciled jobs or browser continuations remain.")
    if any(row[3] not in {"ready", "deleted"} for row in status.get("broker_resources", [])):
        fail("Broker resources have unfinished operations; reconcile them against the provider first.")
    receipt = HOLD.parent / (hold["snapshot_id"] + "-release.json")
    if receipt.exists():
        private_file(receipt)
        if json.loads(receipt.read_text()) != review:
            fail("A different release review already exists; investigate the earlier release attempt.")
    else:
        write_json(receipt, review)
    HOLD.unlink()
    sync_directory(HOLD.parent)
    print(json.dumps({"released": hold["snapshot_id"], "services_started": False, "approved_units": review["services_to_start"]}))


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("gate")
    keygen = sub.add_parser("keygen")
    keygen.add_argument("--key", type=Path, required=True)
    for name in ("backup", "restore", "inspect", "verify", "release"):
        p = sub.add_parser(name)
        if name != "inspect":
            p.add_argument("--config", type=Path, required=True)
        if name in {"backup", "restore", "inspect"}:
            p.add_argument("--key", type=Path, required=True)
            p.add_argument("--scratch", type=Path, required=True)
        if name in {"restore", "inspect"}:
            p.add_argument("--archive", type=Path, required=True)
        if name in {"backup", "restore"}:
            p.add_argument("--quiescent", action="store_true", required=True)
        if name == "backup":
            p.add_argument("--output", type=Path, required=True)
        if name == "restore":
            p.add_argument("--old-host-fenced", required=True)
        if name == "release":
            p.add_argument("--review", type=Path, required=True)
    args = parser.parse_args(argv)
    if args.command == "gate":
        gate()
        return
    if os.geteuid() != 0:
        fail("Run recovery operations as root.")
    os.umask(0o077)
    if args.command == "keygen":
        with args.key.open("xb") as handle:
            handle.write(secrets.token_bytes(32))
            handle.flush()
            os.fsync(handle.fileno())
        sync_directory(args.key.parent)
        return
    if args.command == "inspect":
        with tempfile.TemporaryDirectory(prefix="cm-inspect-", dir=args.scratch) as temporary:
            archive = Path(temporary) / "plain.tar"
            crypt(args.archive, archive, args.key, decrypt=True)
            print(json.dumps(validate_archive(archive), indent=2))
        return
    config = config_read(args.config)
    control_directory()
    with (HOLD.parent / "operation.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        if args.command == "backup":
            backup(args, config)
        elif args.command == "restore":
            restore(args, config)
        elif args.command == "verify":
            print(json.dumps({"hold": json.loads(HOLD.read_text()) if HOLD.exists() else None, "records": report(config)}, indent=2))
        else:
            release(args, config)


if __name__ == "__main__":
    try:
        main()
    except (RecoveryError, OSError, ValueError, KeyError, sqlite3.Error, subprocess.CalledProcessError) as error:
        print("Recovery refused: " + str(error), file=sys.stderr)
        sys.exit(75)
