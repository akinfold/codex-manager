import asyncio
import contextlib
from http.cookies import CookieError, SimpleCookie
import json
import os
import re
from urllib.parse import urlsplit

from asgiref.sync import sync_to_async
from django.conf import settings
from django.core.asgi import get_asgi_application
from django.db import close_old_connections
from django.http.request import split_domain_port, validate_host

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "codex_manager.registry.settings")
django = get_asgi_application()

CONSOLE_PATH = re.compile(
    r"/projects/([a-zA-Z0-9_-]+)/browser/([0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12})/console/\Z",
)


def cookie_scope(scope):
    headers = dict(scope["headers"])
    try:
        host = headers.get(b"host", b"").decode("ascii")
        origin = urlsplit(headers.get(b"origin", b"").decode("ascii"))
        domain, _ = split_domain_port(host)
        scheme = "http" if settings.LOOPBACK_HTTP else "https"
        if (
            not domain or not validate_host(domain, settings.ALLOWED_HOSTS)
            or origin.scheme != scheme or origin.netloc != host
            or origin.path or origin.query or origin.fragment
        ):
            return None
        cookies = SimpleCookie(headers.get(b"cookie", b"").decode("latin-1"))
        return cookies[settings.SESSION_COOKIE_NAME].value
    except (ValueError, KeyError, CookieError):
        return None


@sync_to_async
def authorize(cookie, slug, request_id):
    from django.contrib.auth import get_user
    from django.contrib.sessions.backends.db import SessionStore
    from django.http import HttpRequest

    from .browser_views import configured
    from .models import BrowserSignIn, Project

    close_old_connections()
    try:
        if not configured():
            return None
        request = HttpRequest()
        request.session = SessionStore(session_key=cookie)
        user = get_user(request)
        if not user.is_authenticated or not user.has_perm("registry.manage_projects"):
            return None
        return BrowserSignIn.objects.filter(
            pk=request_id, project__slug=slug, project__owner=user,
            project__state=Project.State.READY, state=BrowserSignIn.State.REQUESTED,
        ).values_list("generation", flat=True).first()
    finally:
        close_old_connections()


async def websocket(scope, receive, send):
    from .browser_views import OWNER_SOCKET

    message = await receive()
    route = CONSOLE_PATH.fullmatch(scope["path"])
    cookie = cookie_scope(scope)
    generation = await authorize(cookie, *route.groups()) if cookie and route else None
    if message["type"] != "websocket.connect" or not generation:
        await send({"type": "websocket.close", "code": 1008})
        return
    writer = None
    accepted = False
    try:
        async with asyncio.timeout(4):
            reader, writer = await asyncio.open_unix_connection(OWNER_SOCKET, limit=65536)
            writer.write(json.dumps({
                "action": "console", "generation": str(generation), "request_id": route[2],
            }).encode() + b"\n")
            await writer.drain()
            if json.loads(await reader.readline()) != {"console": True}:
                await send({"type": "websocket.close", "code": 1008})
                return
        response = {"type": "websocket.accept"}
        if "binary" in scope["subprotocols"]:
            response["subprotocol"] = "binary"
        await send(response)
        accepted = True

        async def operator_input():
            while True:
                data = await receive()
                if data["type"] == "websocket.disconnect":
                    return
                payload = data.get("bytes")
                if not payload or len(payload) > 65536:
                    return
                writer.write(payload)
                await writer.drain()

        async def display():
            while chunk := await reader.read(65536):
                await send({"type": "websocket.send", "bytes": chunk})

        async def session():
            while True:
                await asyncio.sleep(10)
                if await authorize(cookie, *route.groups()) != generation:
                    return

        tasks = [asyncio.create_task(function()) for function in (operator_input, display, session)]
        try:
            await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
    except (OSError, ValueError, TimeoutError):
        if not accepted:
            await send({"type": "websocket.close", "code": 1011})
    finally:
        if writer is not None:
            writer.close()
            with contextlib.suppress(OSError):
                await writer.wait_closed()
        if accepted:
            with contextlib.suppress(OSError, RuntimeError):
                await send({"type": "websocket.close", "code": 1000})


async def application(scope, receive, send):
    if scope["type"] == "websocket":
        await websocket(scope, receive, send)
    else:
        await django(scope, receive, send)
