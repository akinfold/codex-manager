import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from codex_manager.registry import obsidian_sync


class SyncReportTests(unittest.TestCase):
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
