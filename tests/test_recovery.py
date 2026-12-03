import argparse
from contextlib import closing
import importlib.util
import io
import json
import os
import pwd
from pathlib import Path
import shutil
import sqlite3
import subprocess
import tarfile
import tempfile
import unittest
from unittest.mock import patch

from cryptography.exceptions import InvalidTag

SPEC = importlib.util.spec_from_file_location("recovery", Path(__file__).resolve().parents[1] / "deploy/recovery/recovery.py")
recovery = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(recovery)


class RecoveryTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(prefix="cm-recovery-test-")
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.key = self.root / "external.key"
        self.key.write_bytes(os.urandom(32))
        self.key.chmod(0o600)
        self.hold = self.root / "control/hold.json"
        self.hold.parent.mkdir()
        self.addCleanup(patch.stopall)
        patch.object(recovery, "HOLD", self.hold).start()

    def config(self):
        roots = []
        for kind in ("registry", "projects", "codex", "browser", "vault", "configuration"):
            path = self.root / "data" / kind
            path.mkdir(parents=True)
            roots.append({"kind": kind, "path": str(path)})
        db = Path(roots[0]["path"]) / "registry.sqlite3"
        with closing(sqlite3.connect(db)) as connection, connection:
            connection.executescript("""
                CREATE TABLE registry_job (id TEXT, project_id TEXT, kind TEXT, state TEXT, lease_until TEXT, error TEXT);
                CREATE TABLE registry_browsersignin (id TEXT, state TEXT, thread_id TEXT, turn_id TEXT);
                CREATE TABLE registry_project (id TEXT, slug TEXT, state TEXT, agent_vm_creation INTEGER);
                CREATE TABLE registry_testenvironment (id TEXT, state TEXT, external_id TEXT, error TEXT);
                CREATE TABLE registry_secretgrant (id TEXT, state TEXT);
                INSERT INTO registry_project VALUES ('p', 'sample', 'ready', 1);
                INSERT INTO registry_job VALUES ('j1','p','clone','running','old','');
                INSERT INTO registry_job VALUES ('j2','p','clone','queued',NULL,'');
                INSERT INTO registry_job VALUES ('j3','p','clean_assets','queued',NULL,'');
                INSERT INTO registry_browsersignin VALUES ('b1','requested','chat','');
                INSERT INTO registry_browsersignin VALUES ('b2','unknown','chat','');
                INSERT INTO registry_browsersignin VALUES ('b3','sending','chat','');
                INSERT INTO registry_testenvironment VALUES ('vm','provisioning','external','');
                INSERT INTO registry_secretgrant VALUES ('s','active');
            """)
        return {"roots": roots, "units": ["codex-manager-registry.service"], "registry_database": str(db)}

    def make_archive(self, names):
        path = self.root / "unsafe.tar"
        manifest = {"format": 1, "roots": [{"path": "/srv/sample"}], "accounts": [{"uid": 0}], "groups": [{"gid": 0}]}
        with tarfile.open(path, "w") as archive:
            raw = json.dumps(manifest).encode()
            info = tarfile.TarInfo(recovery.MANIFEST)
            info.size = len(raw)
            archive.addfile(info, io.BytesIO(raw))
            directory = tarfile.TarInfo("srv/sample")
            directory.type = tarfile.DIRTYPE
            archive.addfile(directory)
            for name, kind, target in names:
                info = tarfile.TarInfo(name)
                info.type = kind
                info.linkname = target
                archive.addfile(info)
        return path

    def test_authenticated_encryption_rejects_tampering(self):
        plain, encrypted, decoded = [self.root / name for name in ("plain", "encrypted", "decoded")]
        plain.write_bytes(b"private session and tokens" * 10000)
        recovery.crypt(plain, encrypted, self.key)
        self.assertNotIn(b"private session", encrypted.read_bytes())
        recovery.crypt(encrypted, decoded, self.key, decrypt=True)
        self.assertEqual(plain.read_bytes(), decoded.read_bytes())
        decoded.unlink()
        data = bytearray(encrypted.read_bytes())
        data[-20] ^= 1
        encrypted.write_bytes(data)
        with self.assertRaises(InvalidTag):
            recovery.crypt(encrypted, decoded, self.key, decrypt=True)

    def test_wrong_key_fails(self):
        source, encrypted, decoded = [self.root / name for name in ("plain", "encrypted", "decoded")]
        source.write_bytes(b"synthetic")
        recovery.crypt(source, encrypted, self.key)
        self.key.write_bytes(os.urandom(32))
        with self.assertRaises(InvalidTag):
            recovery.crypt(encrypted, decoded, self.key, decrypt=True)

    def test_public_key_file_is_refused(self):
        self.key.chmod(0o644)
        with self.assertRaises(recovery.RecoveryError):
            recovery.private_file(self.key)

    def test_traversal_absolute_and_duplicate_paths_fail(self):
        for paths in [[("../outside", tarfile.REGTYPE, "")], [("/srv/sample/file", tarfile.REGTYPE, "")], [("srv/sample/a", tarfile.REGTYPE, "")] * 2]:
            with self.subTest(paths=paths):
                with self.assertRaises(recovery.RecoveryError):
                    recovery.validate_archive(self.make_archive(paths))

    def test_symlink_parent_and_escaping_hardlink_fail(self):
        for paths in [[("srv/sample/link", tarfile.SYMTYPE, "/etc"), ("srv/sample/link/passwd", tarfile.REGTYPE, "")], [("srv/sample/a", tarfile.LNKTYPE, "../../etc/passwd")]]:
            with self.assertRaises(recovery.RecoveryError):
                recovery.validate_archive(self.make_archive(paths))

    def test_external_symlink_itself_is_preserved(self):
        recovery.validate_archive(self.make_archive([("srv/sample/link", tarfile.SYMTYPE, "/external/data")]))

    def test_gate_requires_control_directory_and_blocks_hold(self):
        recovery.gate()
        self.hold.write_text("{}")
        with self.assertRaises(recovery.RecoveryError):
            recovery.gate()
        self.hold.unlink()
        self.hold.parent.rmdir()
        with self.assertRaises(recovery.RecoveryError):
            recovery.gate()

    def test_quarantine_keeps_browser_evidence_and_safe_queued_jobs(self):
        config = self.config()
        recovery.quarantine(config["registry_database"])
        records = recovery.report(config)
        self.assertEqual([row[2] for row in records["registry_job"]], ["failed", "queued", "failed"])
        self.assertEqual([row[1] for row in records["registry_browsersignin"]], ["requested", "unknown", "unknown"])
        self.assertEqual(records["registry_testenvironment"][0][1], "failed")
        self.assertEqual(records["registry_project"][0][3], 0)
        with closing(sqlite3.connect(config["registry_database"])) as db:
            self.assertEqual(db.execute("SELECT state FROM registry_secretgrant").fetchone()[0], "revoked")

    def test_configuration_rejects_overlapping_roots(self):
        config = self.config()
        config["roots"].append({"kind": "extra", "path": config["roots"][0]["path"] + "/child"})
        path = self.root / "config.json"
        recovery.write_json(path, config)
        with self.assertRaises(recovery.RecoveryError):
            recovery.config_read(path)

    @unittest.skipUnless(os.geteuid() == 0 and shutil.which("getfacl") and shutil.which("git"), "Requires a synthetic Linux root test guest with acl and git")
    def test_complete_encrypted_restore_preserves_git_and_unique_data(self):
        config = self.config()
        patch.object(recovery, "quiescent").start()
        patch.object(recovery, "package_version", return_value="synthetic-test-version").start()
        project = Path(config["roots"][1]["path"])
        def git(*args):
            return subprocess.check_output(["git", "-C", str(project), *args], stderr=subprocess.DEVNULL)
        git("init")
        git("config", "user.name", "Recovery Test")
        git("config", "user.email", "recovery@example.test")
        (project / "tracked").write_text("committed\n")
        git("add", ".")
        git("commit", "-m", "Synthetic recovery fixture")
        (project / "tracked").write_text("staged\n")
        git("add", ".")
        (project / "tracked").write_text("dirty\n")
        (project / "untracked").write_text("unique asset\n")
        git("branch", "unpublished")
        git("worktree", "add", "--detach", str(project / "linked"))
        status = git("status", "--porcelain")
        index = git("show", ":tracked")
        worktrees = git("worktree", "list", "--porcelain")
        for root in config["roots"][2:]:
            (Path(root["path"]) / "unique").write_text("unsynced private synthetic data")
        archive = self.root / "encrypted.backup"
        args = argparse.Namespace(output=archive, key=self.key, scratch=self.root)
        recovery.backup(args, config)
        for root in config["roots"]:
            shutil.rmtree(root["path"])
        args = argparse.Namespace(archive=archive, key=self.key, scratch=self.root, old_host_fenced="Synthetic guest is offline")
        recovery.restore(args, config)
        self.assertTrue(self.hold.exists())
        self.assertEqual(git("status", "--porcelain"), status)
        self.assertEqual(git("show", ":tracked"), index)
        self.assertEqual(git("worktree", "list", "--porcelain"), worktrees)
        self.assertIn(b"unpublished", git("branch", "--list"))
        for root in config["roots"][2:]:
            self.assertEqual((Path(root["path"]) / "unique").read_text(), "unsynced private synthetic data")
        self.assertEqual(recovery.report(config)["registry_browsersignin"][0][1], "requested")
        review = dict.fromkeys(recovery.REVIEWS, "Reviewed synthetic evidence")
        review.update(snapshot_id=json.loads(self.hold.read_text())["snapshot_id"], operator="Synthetic operator", services_to_start=config["units"])
        review_path = self.root / "review.json"
        recovery.write_json(review_path, review)
        recovery.release(argparse.Namespace(review=review_path), config)
        self.assertFalse(self.hold.exists())

    def test_restore_refuses_unfenced_host_before_io(self):
        with self.assertRaises(recovery.RecoveryError):
            recovery.restore(argparse.Namespace(old_host_fenced=""), {})

    def test_backup_refuses_archive_inside_canonical_data(self):
        config = self.config()
        args = argparse.Namespace(output=Path(config["roots"][0]["path"]) / "backup", key=self.key, scratch=self.root)
        with self.assertRaisesRegex(recovery.RecoveryError, "outside all canonical"):
            recovery.backup(args, config)

    def test_restore_refuses_incompatible_package_before_writes(self):
        args = argparse.Namespace(old_host_fenced="Offline synthetic host", scratch=self.root, archive=self.root / "archive", key=self.key)
        with patch.object(recovery, "quiescent"), patch.object(recovery, "crypt"), patch.object(recovery, "validate_archive", return_value={"package_version": "old"}), patch.object(recovery, "package_version", return_value="new"):
            with self.assertRaisesRegex(recovery.RecoveryError, "exact package version"):
                recovery.restore(args, {})
        self.assertFalse(self.hold.exists())

    def test_owner_uid_mismatch_is_refused(self):
        actual = pwd.getpwuid(os.geteuid())
        manifest = {"groups": [], "accounts": [dict(name=actual.pw_name, uid=actual.pw_uid + 1, gid=actual.pw_gid, home=actual.pw_dir, shell=actual.pw_shell, gecos=actual.pw_gecos)]}
        with self.assertRaisesRegex(recovery.RecoveryError, "Account identity differs"):
            recovery.verify_accounts(manifest)

    def test_release_refuses_incomplete_review(self):
        recovery.write_json(self.hold, {"snapshot_id": "example"})
        path = self.root / "review.json"
        recovery.write_json(path, {"snapshot_id": "example", "operator": "test"})
        with self.assertRaises(recovery.RecoveryError):
            recovery.release(argparse.Namespace(review=path), {})

    def test_release_rejects_configuration_changed_after_restore(self):
        recovery.write_json(self.hold, {"snapshot_id": "example", "manifest": {"registry_database": "/original/registry.sqlite3"}})
        path = self.root / "review.json"
        recovery.write_json(path, {"snapshot_id": "example"})
        with self.assertRaisesRegex(recovery.RecoveryError, "configuration differs"):
            recovery.release(argparse.Namespace(review=path), {"registry_database": "/different/registry.sqlite3"})

    def test_release_can_retry_after_receipt_persisted(self):
        config = self.config()
        recovery.quarantine(config["registry_database"])
        manifest = dict(config, package_version="synthetic", databases=[])
        recovery.write_json(self.hold, {"snapshot_id": "example", "manifest": manifest})
        review = dict.fromkeys(recovery.REVIEWS, "Reviewed evidence")
        review.update(snapshot_id="example", operator="Test", services_to_start=config["units"])
        path = self.root / "review.json"
        recovery.write_json(path, review)
        recovery.write_json(self.hold.parent / "example-release.json", review)
        with patch.object(recovery, "package_version", return_value="synthetic"), patch.object(recovery, "verify_accounts"), patch.object(recovery, "quiescent"):
            recovery.release(argparse.Namespace(review=path), config)
        self.assertFalse(self.hold.exists())


if __name__ == "__main__":
    unittest.main()
