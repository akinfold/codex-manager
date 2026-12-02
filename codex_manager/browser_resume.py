"""Fixed-binding browser continuation through the local Codex daemon."""
from __future__ import annotations

import argparse
import json
import os
import re
import socket
import stat
import struct
import time
import uuid

from websockets.sync.client import unix_connect

TIMEOUT = 15
CONFIRM_READS = 8
CONFIRM_INTERVAL = 0.15
MAX_LINE = 4096
SAFE_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,127}\Z")
INSTRUCTIONS = (
    "The owner confirmed that browser sign-in is complete. Continue the existing "
    "authorized task from its parked browser checkpoint. Verify the browser session "
    "before proceeding. Preserve the existing task scope and approval requirements. "
    "Do not request, copy, print, or transmit credentials, cookies, or tokens. "
    "If sign-in is incomplete or another owner decision is needed, stop and ask the owner."
)


class ResumeBlocked(Exception):
    """The continuation was not sent; its prerequisites were not satisfied."""


class DeliveryUnknown(Exception):
    """The continuation may have been sent; reconcile history without retrying."""


def marker(event_id):
    _event(event_id)
    return f"Codex Manager browser continuation {event_id}"


def _event(value):
    if not isinstance(value, str) or str(uuid.UUID(value)) != value:
        raise ValueError("Invalid event ID")


def _validate(thread_id, cwd, event_id, checkpoint=None):
    if not isinstance(thread_id, str) or not SAFE_ID.fullmatch(thread_id):
        raise ValueError("Invalid thread ID")
    if not isinstance(cwd, str) or not cwd.startswith('/') or os.path.normpath(cwd) != cwd or '\x00' in cwd:
        raise ValueError("Invalid working directory")
    _event(event_id)
    if checkpoint is not None and (not isinstance(checkpoint, str) or not SAFE_ID.fullmatch(checkpoint)):
        raise ValueError("Invalid checkpoint")


class _Daemon:
    def __init__(self, path):
        self.deadline = time.monotonic() + TIMEOUT
        self.connection = unix_connect(path, proxy=None, open_timeout=3, close_timeout=1, max_size=8 * 1024 * 1024)
        self.sequence = 0
        self.unsafe = False

    def close(self):
        self.connection.close()

    def send(self, value):
        self.connection.send(json.dumps(value))

    def observe(self, message):
        if not isinstance(message, dict):
            raise ValueError("Invalid daemon message")
        if 'method' not in message:
            return False
        # This client must never answer daemon approval or other server requests.
        if 'id' in message:
            raise ResumeBlocked("Daemon server request pending")
        params = message.get('params', {})
        status = params.get('status') if isinstance(params, dict) else None
        if message['method'] == 'turn/started' or (
            isinstance(status, dict) and (status.get('type') != 'idle' or status.get('activeFlags'))
        ):
            self.unsafe = True
        return True

    def check_pending(self):
        for _ in range(512):
            if self.unsafe:
                raise ResumeBlocked("Daemon activity changed")
            try:
                message = self.connection.recv(timeout=0)
            except TimeoutError:
                return
            if not self.observe(json.loads(message)):
                raise ResumeBlocked("Unexpected daemon response")
        raise ResumeBlocked("Too many daemon messages")

    def request(self, method, params, before_send=None, *, allow_activity=False):
        if self.unsafe and not allow_activity:
            raise ResumeBlocked("Daemon activity changed")
        self.sequence += 1
        request_id = self.sequence
        if before_send:
            before_send()
        self.send({'id': request_id, 'method': method, 'params': params})
        for _ in range(512):
            remaining = self.deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError("Daemon deadline reached")
            message = json.loads(self.connection.recv(timeout=remaining))
            if self.observe(message):
                continue
            if message.get('id') == request_id:
                if 'error' in message or 'result' not in message:
                    raise ResumeBlocked("Daemon rejected request")
                if self.unsafe and not allow_activity and method != 'turn/start':
                    raise ResumeBlocked("Daemon activity changed")
                return message['result']
        raise ResumeBlocked("Too many daemon messages")

    def initialize(self):
        self.request('initialize', {'clientInfo': {'name': 'codex_manager_browser', 'version': '0.1.0'}})
        self.send({'method': 'initialized', 'params': {}})

    def read(self, thread_id, cwd, *, allow_activity=False):
        thread = self.request(
            'thread/read', {'threadId': thread_id, 'includeTurns': True},
            allow_activity=allow_activity,
        )['thread']
        if thread.get('id') != thread_id or thread.get('cwd') != cwd:
            raise ResumeBlocked("Thread binding mismatch")
        return thread


def _idle_checkpoint(thread, event_id, expected=None, *, allow_unloaded=False):
    status = thread.get('status', {})
    turns = thread.get('turns')
    parked_states = {'idle', 'notLoaded'} if allow_unloaded else {'idle'}
    if not isinstance(status, dict) or status.get('type') not in parked_states or status.get('activeFlags') or not isinstance(turns, list) or not turns:
        raise ResumeBlocked("Thread is not parked")
    return _checkpoint(turns[-1], event_id, expected)


def _checkpoint(turn, event_id, expected=None):
    if turn.get('status') != 'completed' or turn.get('itemsView', 'full') != 'full':
        raise ResumeBlocked("Checkpoint is incomplete")
    turn_id = turn.get('id')
    if not isinstance(turn_id, str) or not SAFE_ID.fullmatch(turn_id) or (expected is not None and turn_id != expected):
        raise ResumeBlocked("Checkpoint changed")
    wanted = f"Browser sign-in request {event_id}"
    for item in turn.get('items', []):
        if item.get('type') != 'mcpToolCall' or item.get('tool') != 'request_sign_in' or item.get('status') != 'completed' or item.get('error'):
            continue
        result = item.get('result') or {}
        if result.get('isError'):
            continue
        if any(part.get('type') == 'text' and part.get('text') == wanted for part in result.get('content', [])):
            return turn_id
    raise ResumeBlocked("Browser request marker missing")


def _continuation_turn(thread, event_id, checkpoint=None, expected_turn=None):
    text = marker(event_id) + '\n' + INSTRUCTIONS
    turns = thread['turns']
    found = None
    for index, turn in enumerate(turns):
        if turn.get('itemsView', 'full') != 'full':
            raise ResumeBlocked("Incomplete history")
        turn_id = turn.get('id')
        user_messages = (item for item in turn.get('items', []) if item.get('type') == 'userMessage')
        for position, message in enumerate(user_messages):
            matches = any(part.get('type') == 'text' and part.get('text') == text for part in message.get('content', []))
            if position == 0 and expected_turn is not None and turn_id == expected_turn and not matches:
                raise ResumeBlocked("Daemon returned another turn")
            if not matches:
                continue
            if found is not None or position != 0 or index == 0:
                raise ResumeBlocked("Continuation did not start its own turn")
            _checkpoint(turns[index - 1], event_id, checkpoint)
            if not isinstance(turn_id, str) or not SAFE_ID.fullmatch(turn_id):
                raise ResumeBlocked("Invalid history turn ID")
            found = turn_id
    return found


def _run(socket_path, operation):
    daemon = None
    try:
        daemon = _Daemon(socket_path)
        daemon.initialize()
        return operation(daemon)
    except (ResumeBlocked, DeliveryUnknown):
        raise
    except Exception as exc:
        raise ResumeBlocked("Daemon unavailable or invalid response") from exc
    finally:
        if daemon is not None:
            try:
                daemon.close()
            except Exception:
                pass


def checkpoint_task(socket_path, thread_id, cwd, event_id):
    """Return the last completed browser request checkpoint only while idle."""
    try:
        _validate(thread_id, cwd, event_id)
    except (ValueError, TypeError, AttributeError) as exc:
        raise ResumeBlocked("Invalid request") from exc
    return _run(socket_path, lambda daemon: _idle_checkpoint(daemon.read(thread_id, cwd), event_id, allow_unloaded=True))


def continue_task(socket_path, thread_id, cwd, checkpoint, event_id):
    """Send one fixed continuation after checking the exact parked checkpoint.

    Persist uncertainty before calling this function. DeliveryUnknown must never
    trigger an automatic retry. This operation does not change daemon policies.
    """
    try:
        _validate(thread_id, cwd, event_id, checkpoint)
        if checkpoint is None:
            raise ValueError("Missing checkpoint")
    except (ValueError, TypeError, AttributeError) as exc:
        raise ResumeBlocked("Invalid request") from exc

    def operation(daemon):
        _idle_checkpoint(daemon.read(thread_id, cwd), event_id, checkpoint, allow_unloaded=True)
        resumed = daemon.request('thread/resume', {'threadId': thread_id, 'cwd': cwd, 'excludeTurns': False})['thread']
        if resumed.get('id') != thread_id or resumed.get('cwd') != cwd:
            raise ResumeBlocked("Resume binding mismatch")
        _idle_checkpoint(resumed, event_id, checkpoint)
        _idle_checkpoint(daemon.read(thread_id, cwd), event_id, checkpoint)
        daemon.check_pending()
        sent = False

        def sending():
            nonlocal sent
            sent = True

        try:
            result = daemon.request('turn/start', {
                'threadId': thread_id, 'cwd': cwd,
                'input': [{'type': 'text', 'text': marker(event_id) + '\n' + INSTRUCTIONS, 'text_elements': []}],
            }, before_send=sending)
            turn_id = result['turn']['id']
            if not isinstance(turn_id, str) or not SAFE_ID.fullmatch(turn_id):
                raise ValueError("Invalid turn ID")
            # The daemon can acknowledge input before its history shows the user message.
            for attempt in range(CONFIRM_READS):
                if attempt:
                    time.sleep(CONFIRM_INTERVAL)
                history = daemon.read(thread_id, cwd, allow_activity=True)
                if _continuation_turn(history, event_id, checkpoint, expected_turn=turn_id) == turn_id:
                    return turn_id
            raise ResumeBlocked("Continuation is not confirmed as a new turn")
        except Exception as exc:
            if sent:
                raise DeliveryUnknown("Continuation delivery is uncertain") from exc
            raise

    return _run(socket_path, operation)


def reconcile(socket_path, thread_id, cwd, event_id):
    """Find the exact continuation in user messages without sending new input."""
    try:
        _validate(thread_id, cwd, event_id)
    except (ValueError, TypeError, AttributeError) as exc:
        raise ResumeBlocked("Invalid request") from exc

    def operation(daemon):
        return _continuation_turn(daemon.read(thread_id, cwd), event_id)

    return _run(socket_path, operation)


def _binding(path):
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    try:
        metadata = os.fstat(fd)
        if metadata.st_uid != 0 or not stat.S_ISREG(metadata.st_mode) or metadata.st_mode & 0o022 or metadata.st_size > MAX_LINE:
            raise ValueError("Binding must be root-owned and not writable by group or others")
        with os.fdopen(fd, 'r', encoding='utf-8', closefd=False) as handle:
            value = json.load(handle)
        if set(value) != {'thread_id', 'cwd'}:
            raise ValueError("Invalid fixed binding")
        _validate(value['thread_id'], value['cwd'], '00000000-0000-0000-0000-000000000000')
        return value
    finally:
        os.close(fd)


def _dispatch(request, binding, daemon_path):
    if not isinstance(request, dict) or set(request) - {'action', 'thread_id', 'cwd', 'checkpoint', 'event_id'}:
        raise ResumeBlocked("Invalid request")
    if request.get('thread_id') != binding['thread_id'] or request.get('cwd') != binding['cwd']:
        raise ResumeBlocked("Binding mismatch")
    action = request.get('action')
    args = (daemon_path, binding['thread_id'], binding['cwd'])
    if action == 'continue':
        return continue_task(*args, request.get('checkpoint'), request.get('event_id'))
    if action == 'reconcile':
        return reconcile(*args, request.get('event_id'))
    if action == 'checkpoint':
        return checkpoint_task(*args, request.get('event_id'))
    raise ResumeBlocked("Unknown action")


def _handle_peer(peer, allowed_uid, binding, daemon_path):
    peer.settimeout(TIMEOUT + 2)
    try:
        _pid, uid, _gid = struct.unpack('3i', peer.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize('3i')))
        if uid != allowed_uid:
            raise ResumeBlocked("Peer not authorized")
        data = bytearray()
        deadline = time.monotonic() + 3
        while b'\n' not in data:
            peer.settimeout(max(0.001, deadline - time.monotonic()))
            if time.monotonic() >= deadline:
                raise ResumeBlocked("Request timeout")
            chunk = peer.recv(MAX_LINE + 1 - len(data))
            if not chunk:
                raise ResumeBlocked("Incomplete request")
            data.extend(chunk)
            if len(data) > MAX_LINE:
                raise ResumeBlocked("Request too large")
        if data.count(b'\n') != 1 or not data.endswith(b'\n'):
            raise ResumeBlocked("Expected one JSON line")
        response = {'turn_id': _dispatch(json.loads(data), binding, daemon_path)}
    except DeliveryUnknown:
        response = {'error': 'unknown'}
    except Exception:
        response = {'error': 'blocked'}
    try:
        peer.settimeout(1)
        peer.sendall(json.dumps(response).encode() + b'\n')
    except OSError:
        pass


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--listen', required=True)
    parser.add_argument('--daemon', required=True)
    parser.add_argument('--bindings', required=True)
    parser.add_argument('--registry-uid', type=int, required=True)
    parser.add_argument('--socket-gid', type=int)
    options = parser.parse_args()
    if options.registry_uid < 0 or (options.socket_gid is not None and options.socket_gid < 0):
        parser.error('UID and GID must be nonnegative')
    binding = _binding(options.bindings)
    os.umask(0o077)
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as listener:
        # Never replace an existing path; service setup owns stale socket cleanup.
        listener.bind(options.listen)
        identity = os.lstat(options.listen)
        try:
            if options.socket_gid is not None:
                os.chown(options.listen, -1, options.socket_gid)
            os.chmod(options.listen, 0o660)
            listener.listen(1)
            while True:
                peer, _address = listener.accept()
                with peer:
                    _handle_peer(peer, options.registry_uid, binding, options.daemon)
        finally:
            current = os.lstat(options.listen)
            if (current.st_dev, current.st_ino) == (identity.st_dev, identity.st_ino):
                os.unlink(options.listen)


if __name__ == '__main__':
    main()
