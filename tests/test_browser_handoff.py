import asyncio
from pathlib import Path
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, patch

from codex_manager.browser import Browser


class BrowserHandoffTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.config = {
            "check_url": "https://example.com/check",
            "login_url": "https://example.com/login",
            "check_selector": "#account",
            "project": "sample",
            "thread_id": "sample-thread",
            "cwd": "/srv/sample",
        }
        self.browser = Browser(self.config, Path("/run/browser"), Path("/var/lib/browser"))

    async def test_duplicate_takeover_waits_for_the_same_console(self):
        browser = self.browser
        browser.state = "requested"
        browser.sign_in = "sample-request"
        browser.page = AsyncMock()
        started = asyncio.Event()
        ready = asyncio.Event()

        async def open_console():
            started.set()
            await ready.wait()

        browser.reset_browser = AsyncMock()
        browser.start_console = AsyncMock(side_effect=open_console)
        claim = {
            "action": "takeover",
            "request_id": browser.sign_in,
            "generation": browser.generation,
        }
        first = asyncio.create_task(browser.owner(claim))
        await asyncio.wait_for(started.wait(), 1)
        duplicate = asyncio.create_task(browser.owner(claim))
        try:
            self.assertEqual((await browser.owner({"action": "status"}))["state"], "requested")
        finally:
            ready.set()
            results = await asyncio.gather(first, duplicate)

        self.assertEqual([result["state"] for result in results], ["owner", "owner"])
        browser.reset_browser.assert_awaited_once()
        browser.start_console.assert_awaited_once()

    async def test_probe_distinguishes_challenge_from_sign_in_and_permission_errors(self):
        browser = self.browser
        account = SimpleNamespace(count=AsyncMock(return_value=0))
        challenge = SimpleNamespace(first=SimpleNamespace(is_visible=AsyncMock(return_value=True)))
        probe = SimpleNamespace(
            goto=AsyncMock(),
            close=AsyncMock(),
            locator=Mock(side_effect={"#account": account, "#captcha": challenge}.__getitem__),
        )
        browser.context = SimpleNamespace(new_page=AsyncMock(return_value=probe))
        cases = [
            (200, self.config["check_url"], False, "ambiguous"),
            (200, self.config["login_url"] + "?next=/check", False, "sign-in"),
            (200, self.config["check_url"], True, "challenge"),
            (403, self.config["check_url"], True, "challenge"),
            (403, self.config["check_url"], False, "forbidden"),
            (401, self.config["check_url"], False, "sign-in"),
            (200, "https://another.example/challenge", True, "ambiguous"),
        ]
        with patch.dict(sys.modules, {"playwright.async_api": SimpleNamespace(Error=RuntimeError)}):
            for status, url, configured, expected in cases:
                with self.subTest(status=status, url=url, challenge=configured):
                    self.config.pop("challenge_selector", None)
                    if configured:
                        self.config["challenge_selector"] = "#captcha"
                    probe.url = url
                    probe.goto.return_value = SimpleNamespace(status=status)
                    self.assertEqual(await browser.check_sign_in(), expected)
        self.assertEqual(probe.close.await_count, len(cases))
