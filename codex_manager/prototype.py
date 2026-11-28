"""Loopback-only, fixed-thread continuation pilot."""
import base64
import hmac
import html
import json
import os
from pathlib import Path
import secrets
import signal
import sqlite3
import sys
import threading
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs

from websockets.exceptions import WebSocketException
from websockets.sync.client import unix_connect

TERMINAL = ('completed', 'failed', 'interrupted', 'rejected')


class Pilot:
    def __init__(self, config):
        self.thread_id = config['thread_id']
        self.cwd = str(Path(config['cwd']).resolve(strict=True))
        self.prompt = config['prompt']
        self.port = int(config.get('port', 8765))
        self.socket_path = config.get('socket_path', str(Path.home() / '.codex/app-server-control/app-server-control.sock'))
        if not self.thread_id or not self.prompt or not Path(self.cwd).is_dir() or not 1 <= self.port <= 65535:
            raise ValueError('Invalid fixed binding')
        self.token = Path(config['token_file']).read_text().strip()
        if len(self.token) < 32 or Path(config['token_file']).stat().st_mode & 0o077:
            raise ValueError('Token must be at least 32 characters and private to its owner')
        self.db = sqlite3.connect(config['state_file'], check_same_thread=False)
        self.lock = threading.Lock()
        self.db.execute('CREATE TABLE IF NOT EXISTS submissions (id TEXT PRIMARY KEY, status TEXT NOT NULL, turn_id TEXT, detail TEXT)')
        self.db.execute("UPDATE submissions SET status='unknown', detail='Service restarted before a final result' WHERE status IN ('starting', 'running', 'waiting for owner')")
        self.db.commit()
        self.connection = None
        self.stopping = False

    def update(self, submission, status, turn_id=None, detail=None):
        with self.lock:
            self.db.execute('UPDATE submissions SET status=?, turn_id=COALESCE(?, turn_id), detail=? WHERE id=?', (status, turn_id, detail, submission))
            self.db.commit()

    def submit(self, submission):
        with self.lock:
            existing = self.db.execute('SELECT status FROM submissions WHERE id=?', (submission,)).fetchone()
            if existing:
                return 'This submission already exists: ' + existing[0]
            if self.stopping or self.db.execute("SELECT 1 FROM submissions WHERE status NOT IN ('completed','failed','interrupted','rejected') LIMIT 1").fetchone():
                return 'A submission is unresolved. Reconcile it before starting another.'
            self.db.execute('INSERT INTO submissions VALUES (?, ?, NULL, NULL)', (submission, 'starting'))
            self.db.commit()
        threading.Thread(target=self.run, args=(submission,), daemon=True).start()
        return 'Submission accepted.'

    def run(self, submission):
        sent_turn = False
        connection = None
        try:
            connection = unix_connect(self.socket_path, proxy=None, open_timeout=10, close_timeout=2)
            with self.lock:
                if self.stopping:
                    return
                self.connection = connection

            def send(message):
                connection.send(json.dumps(message))

            send({'id': 1, 'method': 'initialize', 'params': {'clientInfo': {'name': 'codex_manager_pilot', 'version': '0.1.0'}}})
            turn_id = None
            for payload in connection:
                message = json.loads(payload)
                if 'method' in message and 'id' in message:
                    self.update(submission, 'waiting for owner', detail='A server request is pending; this pilot does not answer it')
                    continue
                if message.get('id') in (1, 2, 3) and 'error' in message:
                    self.update(submission, 'rejected' if not sent_turn else 'unknown', detail='Server rejected a request; inspect the daemon history')
                    return
                if message.get('id') == 1 and 'result' in message:
                    send({'method': 'initialized', 'params': {}})
                    send({'id': 2, 'method': 'thread/resume', 'params': {'threadId': self.thread_id, 'excludeTurns': True}})
                elif message.get('id') == 2 and 'result' in message:
                    thread = message['result']['thread']
                    if thread.get('id') != self.thread_id or not thread.get('cwd') or str(Path(thread['cwd']).resolve()) != self.cwd:
                        self.update(submission, 'rejected', detail='Resumed thread ID or working directory does not match the fixed binding')
                        return
                    # Persist uncertainty before sending: a lost response cannot cause a retry.
                    self.update(submission, 'unknown', detail='Turn submission may have reached the daemon')
                    sent_turn = True
                    send({'id': 3, 'method': 'turn/start', 'params': {'threadId': self.thread_id, 'cwd': self.cwd, 'input': [{'type': 'text', 'text': self.prompt}]}})
                elif message.get('id') == 3 and 'result' in message:
                    turn_id = message['result']['turn']['id']
                    self.update(submission, 'running', turn_id, 'Turn accepted; waiting for completion')
                elif message.get('method') == 'turn/completed':
                    params = message.get('params', {})
                    turn = params.get('turn', {})
                    if params.get('threadId') == self.thread_id and turn_id and turn.get('id') == turn_id:
                        status = turn.get('status')
                        self.update(submission, status if status in TERMINAL else 'unknown', turn_id, 'Final notification received')
                        return
            self.update(submission, 'unknown' if sent_turn else 'rejected', detail='Daemon disconnected before a final result')
        except (OSError, WebSocketException, ValueError, KeyError, TypeError) as exc:
            self.update(submission, 'unknown' if sent_turn else 'rejected', detail='Connection or protocol error: ' + type(exc).__name__)
        finally:
            with self.lock:
                if self.connection is connection:
                    self.connection = None
            if connection:
                connection.close()

    def rows(self):
        with self.lock:
            return self.db.execute('SELECT id, status, turn_id, detail FROM submissions ORDER BY rowid DESC LIMIT 20').fetchall()


def serve(pilot):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_args):
            pass

        def authorized(self):
            if self.headers.get('Host') != f'127.0.0.1:{pilot.port}':
                return False
            try:
                scheme, value = self.headers.get('Authorization', '').split(' ', 1)
                decoded = base64.b64decode(value, validate=True).decode()
                user, token = decoded.split(':', 1)
                return scheme == 'Basic' and user == 'pilot' and hmac.compare_digest(token, pilot.token)
            except (ValueError, UnicodeError):
                return False

        def show(self, notice=''):
            if not self.authorized():
                self.send_response(401)
                self.send_header('WWW-Authenticate', 'Basic realm="Codex pilot"')
                self.end_headers()
                return
            rows = ''.join('<li>' + html.escape(' | '.join(str(x or '') for x in row)) + '</li>' for row in pilot.rows())
            body = ('<!doctype html><html lang="en"><meta charset="utf-8"><title>Continuation pilot</title>'
                    '<h1>Continuation pilot</h1><p>Fixed thread and prompt are configured on the server.</p>'
                    f'<p>{html.escape(notice)}</p><form method="post"><input type="hidden" name="id" value="{uuid.uuid4()}">'
                    '<button>Send fixed continuation</button></form><p>Refresh for status. Pending owner requests are not approved here.</p>'
                    f'<ul>{rows}</ul></html>').encode()
            self.send_response(200)
            self.send_header('Content-Type', 'text/html; charset=utf-8')
            self.send_header('Cache-Control', 'no-store')
            self.send_header('Content-Security-Policy', "default-src 'none'; form-action 'self'; base-uri 'none'; frame-ancestors 'none'")
            self.send_header('Content-Length', str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            self.show()

        def do_POST(self):
            if not self.authorized():
                self.show()
                return
            if self.headers.get('Origin') != f'http://127.0.0.1:{pilot.port}' or self.headers.get('Content-Type') != 'application/x-www-form-urlencoded':
                self.send_error(403)
                return
            try:
                length = int(self.headers.get('Content-Length', '0'))
                if not 0 < length <= 256:
                    raise ValueError()
                submission = parse_qs(self.rfile.read(length).decode())['id'][0]
                if str(uuid.UUID(submission)) != submission:
                    raise ValueError()
            except (ValueError, KeyError, UnicodeError):
                self.send_error(400)
                return
            self.show(pilot.submit(submission))

    server = ThreadingHTTPServer(('127.0.0.1', pilot.port), Handler)
    def stop(_signum, _frame):
        print('Stopping: any unfinished submission will be marked unknown on restart.', flush=True)
        threading.Thread(target=server.shutdown, daemon=True).start()
    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    print(f'Listening on 127.0.0.1:{pilot.port}', flush=True)
    try:
        server.serve_forever()
    finally:
        server.server_close()
        with pilot.lock:
            pilot.stopping = True
            connection = pilot.connection
        if connection:
            connection.close()


if __name__ == '__main__':
    os.umask(0o077)
    with open(sys.argv[1], encoding='utf-8') as config_file:
        serve(Pilot(json.load(config_file)))
