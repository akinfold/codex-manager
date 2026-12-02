"""Own the persistent browser, its agent tools, and the operator console."""

import asyncio
import contextlib
import json
import os
from pathlib import Path
import socket
import struct
import sys
from urllib.parse import urlsplit
from uuid import uuid4

MAX_REQUEST = 8192
SIGN_IN_ERRORS = {
    "sign-in": "Sign-in is required. Call request_sign_in for the owner.",
    "challenge": "The site requires a CAPTCHA. Call request_sign_in for the owner to complete it.",
    "forbidden": "The site denied access. Check that the signed-in account has permission.",
    "network": "The site could not be reached. Try again when it is available.",
    "ambiguous": "The site returned an unexpected page. Call request_sign_in if the owner should check the browser.",
}


class BrowserError(Exception):
    pass


def origin(url):
    endpoint = urlsplit(url)
    if endpoint.scheme != "https" or not endpoint.hostname or endpoint.username is not None:
        raise ValueError("A browser endpoint must use HTTPS without URL credentials")
    return endpoint.hostname, endpoint.port or 443


def peer_uid(writer):
    connection = writer.get_extra_info("socket")
    credentials = connection.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12)
    return struct.unpack("3i", credentials)[1]


def request(path, action, **params):
    payload = json.dumps({"action": action, **params}).encode() + b"\n"
    try:
        with socket.socket(socket.AF_UNIX) as connection:
            connection.settimeout(35)
            connection.connect(str(path))
            connection.sendall(payload)
            with connection.makefile("rb") as stream:
                reply = json.loads(stream.readline(MAX_REQUEST * 4))
    except (OSError, ValueError) as error:
        raise BrowserError("Browser service unavailable") from error
    if not isinstance(reply, dict):
        raise BrowserError("Browser service unavailable")
    return reply


async def wait_for_path(path, process):
    for _ in range(100):
        if path.exists():
            return
        if process.returncode is not None:
            break
        await asyncio.sleep(0.1)
    raise RuntimeError("Display or console did not start")


async def stop_process(process):
    if process and process.returncode is None:
        with contextlib.suppress(ProcessLookupError):
            process.terminate()
        try:
            await asyncio.wait_for(process.wait(), 3)
        except TimeoutError:
            with contextlib.suppress(ProcessLookupError):
                process.kill()
            await process.wait()


async def copy_stream(source, target):
    while chunk := await source.read(65536):
        target.write(chunk)
        await target.drain()


class Browser:
    def __init__(self, config, runtime, profile):
        self.config = config
        self.runtime = runtime
        self.profile = profile
        self.site = origin(config["check_url"])
        origin(config["login_url"])
        self.generation = str(uuid4())
        self.state = "locked"
        self.sign_in = None
        self.outcome = ""
        self.playwright = None
        self.proxy = None
        self.display = None
        self.context = None
        self.page = None
        self.vnc = None
        self.vnc_socket = runtime / "vnc.sock"
        self.console = None
        self.operation = None
        self.control = asyncio.Lock()

    def status(self):
        return {
            "state": self.state,
            "project": self.config["project"],
            "thread_id": self.config["thread_id"],
            "cwd": self.config["cwd"],
            "generation": self.generation,
            "request_id": self.sign_in,
            "outcome": self.outcome,
        }

    async def start(self):
        from playwright.async_api import async_playwright

        self.profile.mkdir(mode=0o700, parents=True, exist_ok=True)
        display = ":90"
        environment = os.environ.copy()
        environment["DISPLAY"] = display
        authority = self.profile / "Xauthority"
        authority.touch(mode=0o600, exist_ok=True)
        environment["XAUTHORITY"] = str(authority)
        self.environment = environment
        xauth = await asyncio.create_subprocess_exec(
            "/usr/bin/xauth", "-f", str(authority), "add",
            display, ".", uuid4().hex,
            stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL,
        )
        if await xauth.wait():
            raise RuntimeError("Could not authorize the virtual display")
        self.display = await asyncio.create_subprocess_exec(
            "/usr/bin/Xvfb", display, "-screen", "0", "1280x800x24",
            "-nolisten", "tcp", "-auth", str(authority),
            stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL,
        )
        await wait_for_path(Path("/tmp/.X11-unix/X90"), self.display)
        self.proxy = await asyncio.create_subprocess_exec(
            sys.executable, "-m", "codex_manager.browser_egress", "bridge",
            "--socket", self.config["egress_socket"], "--port", "18080",
        )
        for _ in range(100):
            try:
                _, writer = await asyncio.open_connection("127.0.0.1", 18080)
            except OSError:
                if self.proxy.returncode is not None:
                    break
                await asyncio.sleep(0.1)
            else:
                writer.close()
                await writer.wait_closed()
                self.playwright = await async_playwright().start()
                return
        raise RuntimeError("Browser proxy did not start")

    async def launch(self):
        self.context = await self.playwright.chromium.launch_persistent_context(
            str(self.profile / "chromium"),
            headless=False,
            chromium_sandbox=True,
            env=self.environment,
            accept_downloads=False,
            no_viewport=True,
            proxy={"server": "http://127.0.0.1:18080"},
            args=[
                "--proxy-bypass-list=<-loopback>", "--disable-quic",
                "--no-default-browser-check", "--disable-features=Translate",
                "--window-position=0,0", "--window-size=1280,800", "--kiosk",
            ],
            timeout=10000,
        )
        self.context.set_default_timeout(5000)
        self.page = self.context.pages[0] if self.context.pages else await self.context.new_page()
        for other in self.context.pages:
            if other != self.page:
                await other.close()

    async def close_browser(self):
        if self.context is not None:
            await asyncio.wait_for(self.context.close(), 8)
            self.context = None
            self.page = None

    async def reset_browser(self):
        await self.stop_console()
        if self.operation is not None:
            self.operation.cancel()
            await asyncio.gather(self.operation, return_exceptions=True)
            self.operation = None
        await self.close_browser()
        await self.launch()

    async def check_sign_in(self):
        from playwright.async_api import Error

        probe = await self.context.new_page()
        try:
            response = await probe.goto(
                self.config["check_url"], timeout=7000, wait_until="domcontentloaded",
            )
            if response is None or response.status >= 500:
                return "network"
            page_site = origin(probe.url)
            same_site = page_site == self.site
            challenge = self.config.get("challenge_selector")
            if same_site and challenge and response.status in {200, 401, 403}:
                if await probe.locator(challenge).first.is_visible():
                    return "challenge"
            if response.status == 403:
                return "forbidden"
            if response.status == 401:
                return "sign-in"
            if response.status != 200:
                return "ambiguous"
            if same_site and await probe.locator(self.config["check_selector"]).count():
                return "ready"
            login_url = self.config["login_url"]
            if page_site == origin(login_url) and urlsplit(probe.url).path == urlsplit(login_url).path:
                return "sign-in"
            return "ambiguous"
        except (Error, ValueError):
            return "network"
        finally:
            await probe.close()

    async def start_console(self):
        self.vnc_socket.unlink(missing_ok=True)
        self.vnc = await asyncio.create_subprocess_exec(
            "/usr/bin/x11vnc", "-display", self.environment["DISPLAY"],
            "-auth", self.environment["XAUTHORITY"],
            "-unixsock", str(self.vnc_socket), "-rfbport", "0", "-no6", "-nopw",
            "-forever", "-nevershared", "-noclipboard", "-nosetclipboard",
            "-nosel", "-noxrecord", "-noxfixes", "-noxdamage", "-quiet",
            stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL,
        )
        await wait_for_path(self.vnc_socket, self.vnc)

    async def stop_console(self):
        if self.console is not None:
            self.console.cancel()
            await asyncio.gather(self.console, return_exceptions=True)
            self.console = None
        await stop_process(self.vnc)
        self.vnc = None
        self.vnc_socket.unlink(missing_ok=True)

    def matches(self, params):
        return (
            params.get("generation") == self.generation
            and params.get("request_id") == self.sign_in
            and self.sign_in is not None
        )

    async def owner(self, params):
        action = params.get("action")
        if action == "status":
            return self.status()
        async with self.control:
            try:
                return await self.apply_owner_action(action, params)
            except Exception:
                self.state = "locked"
                self.outcome = "unavailable"
                with contextlib.suppress(Exception):
                    await self.stop_console()
                    await self.close_browser()
                return self.status()

    async def apply_owner_action(self, action, params):
        if action == "enable" and self.state in {"locked", "revoked"}:
            if params.get("generation") != self.generation:
                return {"error": "stale"}
            self.state = "checking"
            await self.reset_browser()
            self.sign_in = None
            self.outcome = ""
            self.state = "ready"
        elif action == "pause" and self.state == "ready" and params.get("generation") == self.generation:
            self.state = "revoked"
            if self.operation is not None:
                self.operation.cancel()
                await asyncio.gather(self.operation, return_exceptions=True)
            await self.close_browser()
        elif not self.matches(params):
            return {"error": "stale"}
        elif action == "takeover" and self.state in {"requested", "action", "owner"}:
            if self.state != "owner":
                # Keep the request visible so concurrent claims can wait for the same console.
                await self.reset_browser()
                destination = "check_url" if self.outcome == "challenge" else "login_url"
                await self.page.goto(self.config[destination], timeout=7000, wait_until="domcontentloaded")
                await self.start_console()
                self.state = "owner"
        elif action == "verify" and self.state in {"owner", "verified"}:
            if self.state != "verified":
                self.state = "checking"
                await self.stop_console()
                clean_page = await self.context.new_page()
                for page in self.context.pages:
                    if page != clean_page:
                        await page.close()
                self.page = clean_page
                self.outcome = await self.check_sign_in()
                self.state = "verified" if self.outcome == "ready" else "action"
        elif action == "release" and self.state == "verified":
            self.state = "checking"
            self.outcome = await self.check_sign_in()
            self.state = "ready" if self.outcome == "ready" else "action"
        elif action == "hold" and self.state == "ready":
            self.state = "verified"
            await self.reset_browser()
        elif action in {"cancel", "park"}:
            self.state = "revoked"
            if self.operation is not None:
                self.operation.cancel()
                await asyncio.gather(self.operation, return_exceptions=True)
            await self.stop_console()
            await self.close_browser()
        else:
            return {"error": "invalid"}
        return self.status()

    async def agent(self, params):
        if self.state != "ready" or self.control.locked() or self.operation is not None:
            return {"error": "Browser is unavailable while sign-in or another operation is in progress."}
        self.operation = asyncio.create_task(self.run_tool(params))
        try:
            return await self.operation
        except asyncio.CancelledError:
            return {"error": "Browser access was revoked."}
        except Exception:
            return {"error": "The browser operation could not be completed."}
        finally:
            self.operation = None

    async def run_tool(self, params):
        action = params.get("action")
        result = await self.check_sign_in()
        if self.state != "ready":
            return {"error": "Browser access was revoked."}
        if action == "request_sign_in":
            if result == "ready":
                return {"error": "The site is already signed in."}
            if result in {"forbidden", "network"}:
                return {"error": SIGN_IN_ERRORS[result]}
            self.sign_in = str(uuid4())
            self.outcome = result
            self.state = "requested"
            await self.close_browser()
            return {"text": "Browser sign-in request " + self.sign_in}
        if result != "ready":
            return {"error": SIGN_IN_ERRORS[result]}
        if action == "open_page":
            url = params.get("url", "")
            if origin(url) != self.site:
                return {"error": "Open a page on the configured site."}
            await self.page.goto(url, wait_until="domcontentloaded", timeout=8000)
        if origin(self.page.url) != self.site:
            return {"error": "The current page is outside the configured site."}
        if action == "click_button":
            name = params.get("name", "")
            if not isinstance(name, str) or not 1 <= len(name) <= 120:
                return {"error": "Enter an exact button name."}
            await self.page.get_by_role("button", name=name, exact=True).click()
            return {"text": "Button clicked. Check the site for the result before repeating the action."}
        if action not in {"open_page", "snapshot"}:
            return {"error": "Unknown browser tool."}
        result = await self.check_sign_in()
        if self.state != "ready":
            return {"error": "Browser access was revoked."}
        if result != "ready":
            return {"error": SIGN_IN_ERRORS[result]}
        snapshot = await self.page.locator("body").aria_snapshot(timeout=3000)
        return {"text": snapshot[:8000]}

    async def attach(self, params, reader, writer):
        if not self.matches(params) or self.state != "owner" or self.console is not None:
            writer.write(b'{"error":"unavailable"}\n')
            return
        self.console = asyncio.create_task(self.relay_console(reader, writer))
        try:
            await self.console
        except (OSError, asyncio.CancelledError, TimeoutError):
            pass
        finally:
            self.console = None

    async def relay_console(self, reader, writer):
        remote_reader, remote_writer = await asyncio.open_unix_connection(self.vnc_socket)
        try:
            writer.write(b'{"console":true}\n')
            await writer.drain()
            async with asyncio.timeout(600):
                tasks = [
                    asyncio.create_task(copy_stream(reader, remote_writer)),
                    asyncio.create_task(copy_stream(remote_reader, writer)),
                ]
                try:
                    await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
                finally:
                    for task in tasks:
                        task.cancel()
                    await asyncio.gather(*tasks, return_exceptions=True)
        finally:
            remote_writer.close()
            await remote_writer.wait_closed()

    async def handle(self, reader, writer, owner):
        try:
            expected = self.config["registry_uid" if owner else "agent_uid"]
            if peer_uid(writer) != expected:
                return
            async with asyncio.timeout(4):
                params = json.loads(await reader.readline())
            if not isinstance(params, dict):
                return
            if owner and params.get("action") == "console":
                await self.attach(params, reader, writer)
                return
            result = await (self.owner(params) if owner else self.agent(params))
            writer.write(json.dumps(result).encode() + b"\n")
            await writer.drain()
        except (OSError, TimeoutError, ValueError):
            pass
        finally:
            writer.close()
            with contextlib.suppress(OSError):
                await writer.wait_closed()


async def serve(config):
    runtime = Path("/run/codex-manager-browser")
    browser = Browser(config, runtime, Path("/var/lib/codex-manager-browser"))
    await browser.start()

    async def listener(name, owner):
        path = runtime / name
        path.unlink(missing_ok=True)

        async def handler(reader, writer):
            await browser.handle(reader, writer, owner)

        server = await asyncio.start_unix_server(handler, path, limit=MAX_REQUEST)
        path.chmod(0o660)
        return server

    async with await listener("owner.sock", True), await listener("agent.sock", False):
        await asyncio.Event().wait()


if __name__ == "__main__":
    asyncio.run(serve(json.loads(Path(sys.argv[1]).read_text())))
