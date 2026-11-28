import io
import json
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from codex_manager.registry import obsidian_sync


class SyncReportTests(unittest.TestCase):
    def test_sync_process_transfers_notes_and_recovers_after_failure(self):
        class EndOfTest(Exception):
            pass

        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            runtime, vault, peer = root / "sync", root / "vault", root / "peer"
            for directory in (runtime, vault, peer):
                directory.mkdir()
            (peer / "incoming.md").write_text("First peer edit.\n")
            (vault / "outgoing.md").write_text("First vault edit.\n")
            unavailable = root / "unavailable"
            client = root / "ob"
            client.write_text(
                "#!/bin/sh -eu\n"
                'test "$#" -eq 3\n'
                'test "$1" = sync\n'
                'test "$2" = --path\n'
                'root=$(dirname "$3")\n'
                'test ! -e "$root/unavailable" || exit 1\n'
                'cp "$root/peer/incoming.md" "$3/.incoming"\n'
                'mv "$3/.incoming" "$3/incoming.md"\n'
                'cp "$3/outgoing.md" "$root/peer/.outgoing"\n'
                'mv "$root/peer/.outgoing" "$root/peer/outgoing.md"\n'
            )
            client.chmod(0o700)
            command = str(client), *obsidian_sync.SYNC_COMMAND[1:-1], str(vault)
            reports = []
            now = 1000

            def fail_next_run():
                self.assertEqual((vault / "incoming.md").read_text(), "First peer edit.\n")
                self.assertEqual((peer / "outgoing.md").read_text(), "First vault edit.\n")
                unavailable.touch()
                (peer / "incoming.md").write_text("Second peer edit.\n")
                (vault / "outgoing.md").write_text("Second vault edit.\n")

            def restore_peer():
                self.assertEqual((vault / "incoming.md").read_text(), "First peer edit.\n")
                self.assertEqual((peer / "outgoing.md").read_text(), "First vault edit.\n")
                unavailable.unlink()

            def stop_after_recovery():
                raise EndOfTest

            actions = iter((fail_next_run, restore_peer, stop_after_recovery))

            def after_run(delay):
                nonlocal now
                report = obsidian_sync.read_report()
                self.assertIsNotNone(report.last_success)
                reports.append((report.state, report.last_success.timestamp()))
                now += delay
                next(actions)()

            clock = SimpleNamespace(time=lambda: now, sleep=after_run)
            with (
                patch.multiple(obsidian_sync, RUNTIME_DIRECTORY=runtime, SYNC_COMMAND=command, time=clock),
                redirect_stdout(io.StringIO()) as output,
                self.assertRaises(EndOfTest),
            ):
                obsidian_sync.main()

            self.assertEqual(reports, [
                ("In sync", 1000), ("Verification required", 1000), ("In sync", 1120),
            ])
            self.assertEqual(output.getvalue(), "Obsidian Headless exited with status 1.\n")
            self.assertEqual((vault / "incoming.md").read_text(), "Second peer edit.\n")
            self.assertEqual((peer / "outgoing.md").read_text(), "Second vault edit.\n")

    def test_only_a_recent_success_marks_the_connection_in_sync(self):
        with tempfile.TemporaryDirectory() as temporary:
            runtime = Path(temporary) / "sync"
            with patch.object(obsidian_sync, "RUNTIME_DIRECTORY", runtime), \
                    patch.object(obsidian_sync.time, "time", return_value=1000):
                self.assertEqual(obsidian_sync.read_report().state, "Disconnected")
                runtime.mkdir()
                self.assertEqual(obsidian_sync.read_report().state, "Verification required")

                obsidian_sync.publish_report(True, 1000)
                healthy = obsidian_sync.read_report()
                self.assertEqual(healthy.state, "In sync")
                self.assertEqual(healthy.last_success.timestamp(), 1000)

                for success, stamp in [(False, 1000), (True, 500)]:
                    with self.subTest(success=success, stamp=stamp):
                        obsidian_sync.publish_report(success, stamp)
                        report = obsidian_sync.read_report()
                        self.assertEqual(report.state, "Verification required")
                        self.assertEqual(report.last_success.timestamp(), stamp)

    def test_invalid_reports_require_verification(self):
        with tempfile.TemporaryDirectory() as temporary:
            runtime = Path(temporary)
            path = runtime / "status.json"
            with patch.object(obsidian_sync, "RUNTIME_DIRECTORY", runtime), \
                    patch.object(obsidian_sync.time, "time", return_value=1000):
                reports = [
                    "{", json.dumps([]), '{"healthy": "true", "last_success": 1000}',
                    '{"healthy": true, "last_success": true}', '{"healthy": true, "last_success": 1001}',
                ]
                for payload in reports:
                    with self.subTest(payload=payload):
                        path.write_text(payload)
                        report = obsidian_sync.read_report()
                        self.assertEqual(report.state, "Verification required")
                        self.assertIsNone(report.last_success)
                path.unlink()
                fixture = runtime / "fixture.json"
                fixture.write_text('{"healthy": true, "last_success": 1000}')
                path.symlink_to(fixture)
                self.assertEqual(obsidian_sync.read_report().state, "Verification required")
