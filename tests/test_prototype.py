import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from codex_manager.prototype import Pilot


class FakeConnection:
    def __init__(self, messages):
        self.received = messages
        self.sent = []
        self.closed = False

    def __iter__(self):
        return (json.dumps(message) for message in self.received)

    def send(self, payload):
        self.sent.append(json.loads(payload))

    def close(self):
        self.closed = True


def response(request_id, result):
    return {'id': request_id, 'result': result}


class PilotTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        root = Path(self.temp.name)
        token = root / 'token'
        token.write_text('a' * 40)
        token.chmod(0o600)
        self.pilot = Pilot({'thread_id': 'test-thread', 'cwd': str(root), 'prompt': 'Continue the test.',
                            'token_file': str(token), 'state_file': str(root / 'state.sqlite')})
        self.cwd = str(root.resolve())
        self.addCleanup(self.pilot.db.close)

    def run_pilot(self, messages):
        connection = FakeConnection(messages)
        with self.pilot.lock:
            self.pilot.db.execute("INSERT INTO submissions VALUES ('one', 'starting', NULL, NULL)")
            self.pilot.db.commit()
        with patch('codex_manager.prototype.unix_connect', return_value=connection) as connect:
            self.pilot.run('one')
        connect.assert_called_once_with(self.pilot.socket_path, proxy=None, open_timeout=10, close_timeout=2)
        self.assertTrue(connection.closed)
        return connection.sent

    def test_matching_completion_and_duplicate(self):
        messages = [response(1, {}), response(2, {'thread': {'id': 'test-thread', 'cwd': self.cwd}}),
                    response(3, {'turn': {'id': 'turn-1'}}),
                    {'method': 'turn/completed', 'params': {'threadId': 'test-thread', 'turn': {'id': 'turn-1', 'status': 'completed'}}}]
        sent = self.run_pilot(messages)
        self.assertEqual([item['method'] for item in sent], ['initialize', 'initialized', 'thread/resume', 'turn/start'])
        self.assertEqual(self.pilot.rows()[0][1:3], ('completed', 'turn-1'))
        self.assertIn('already exists', self.pilot.submit('one'))

    def test_binding_mismatch_never_starts_turn(self):
        sent = self.run_pilot([response(1, {}), response(2, {'thread': {'id': 'other', 'cwd': self.cwd}})])
        self.assertNotIn('turn/start', [item['method'] for item in sent])
        self.assertEqual(self.pilot.rows()[0][1], 'rejected')

    def test_disconnect_after_send_blocks_retry(self):
        self.run_pilot([response(1, {}), response(2, {'thread': {'id': 'test-thread', 'cwd': self.cwd}})])
        self.assertEqual(self.pilot.rows()[0][1], 'unknown')
        self.assertIn('unresolved', self.pilot.submit('two'))

    def test_server_request_is_not_answered(self):
        sent = self.run_pilot([response(1, {}), response(2, {'thread': {'id': 'test-thread', 'cwd': self.cwd}}),
                               response(3, {'turn': {'id': 'turn-1'}}),
                               {'id': 42, 'method': 'item/commandExecution/requestApproval', 'params': {}}])
        self.assertFalse(any(item.get('id') == 42 for item in sent))
        self.assertEqual(self.pilot.rows()[0][1], 'unknown')


if __name__ == '__main__':
    unittest.main()
