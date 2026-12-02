"""Mocked daemon checks for the fixed browser continuation transport."""
import json
import struct
import unittest
from unittest.mock import patch

from codex_manager import browser_resume as transport

EVENT = '12345678-1234-1234-1234-123456789abc'
THREAD = 'thread-1'
CWD = '/srv/synthetic-browser'
CHECKPOINT = 'turn-parked'


def user_message(text):
    return {'type': 'userMessage', 'content': [{'type': 'text', 'text': text}]}


def continuation_turn(*preceding_items):
    text = transport.marker(EVENT) + '\n' + transport.INSTRUCTIONS
    return {'id': 'turn-new', 'status': 'inProgress', 'items': [*preceding_items, user_message(text)]}


def parked():
    return {'id': THREAD, 'cwd': CWD, 'status': {'type': 'idle'}, 'turns': [{
        'id': CHECKPOINT, 'status': 'completed', 'itemsView': 'full',
        'items': [{'type': 'mcpToolCall', 'tool': 'request_sign_in', 'status': 'completed',
                   'result': {'content': [{'type': 'text', 'text': f'Browser sign-in request {EVENT}'}]}}],
    }]}


class FakeConnection:
    def __init__(self, transform=None, fail_send=False):
        self.sent = []
        self.pending = []
        self.transform = transform
        self.fail_send = fail_send
        self.closed = False

    def send(self, raw):
        message = json.loads(raw)
        self.sent.append(message)
        if 'id' not in message:
            return
        method = message['method']
        if self.fail_send and method == 'turn/start':
            raise OSError('Disconnected during send')
        if method == 'initialize':
            result = {}
        elif method == 'turn/start':
            result = {'turn': {'id': 'turn-new'}}
        else:
            thread = parked()
            if any(request['method'] == 'turn/start' for request in self.sent):
                thread['turns'].append(continuation_turn())
            result = {'thread': thread}
        response = {'id': message['id'], 'result': result}
        if self.transform:
            response = self.transform(method, response)
        self.pending.extend(response if isinstance(response, list) else [response])

    def recv(self, timeout=None):
        if not self.pending:
            raise TimeoutError('No response')
        return json.dumps(self.pending.pop(0))

    def close(self):
        self.closed = True


class TransportTests(unittest.TestCase):
    def run_continue(self, connection):
        with patch.object(transport, 'unix_connect', return_value=connection):
            return transport.continue_task('/daemon.sock', THREAD, CWD, CHECKPOINT, EVENT)

    def assert_no_start(self, connection):
        self.assertNotIn('turn/start', [message.get('method') for message in connection.sent])
        self.assertTrue(connection.closed)

    def test_exact_idle_checkpoint_starts_once_without_policy_overrides(self):
        connection = FakeConnection()
        self.assertEqual(self.run_continue(connection), 'turn-new')
        self.assertEqual([x['method'] for x in connection.sent], [
            'initialize', 'initialized', 'thread/read', 'thread/resume', 'thread/read', 'turn/start', 'thread/read'])
        params = connection.sent[-2]['params']
        self.assertEqual(set(params), {'threadId', 'cwd', 'input'})
        self.assertEqual(params['input'][0]['text'], transport.marker(EVENT) + '\n' + transport.INSTRUCTIONS)
        self.assertEqual(connection.sent[3]['params'], {'threadId': THREAD, 'cwd': CWD, 'excludeTurns': False})

    def test_binding_and_parked_state_changes_block_before_send(self):
        mutations = [
            lambda t: t.update(id='another-thread'),
            lambda t: t.update(cwd='/other'),
            lambda t: t.update(status={'type': 'active', 'activeFlags': ['waitingOnApproval']}),
            lambda t: t.update(status={'type': 'idle', 'activeFlags': ['waitingOnUserInput']}),
            lambda t: t.update(status={'type': 'notLoaded'}),
            lambda t: t['turns'][-1].update(id='changed'),
            lambda t: t['turns'][-1].update(status='interrupted'),
            lambda t: t['turns'][-1].update(itemsView='summary'),
            lambda t: t['turns'][-1]['items'][0].update(tool='different_tool'),
            lambda t: t['turns'][-1]['items'][0]['result']['content'][0].update(text=f'quoted Browser sign-in request {EVENT}'),
            lambda t: t['turns'][-1]['items'][0]['result'].update(isError=True),
        ]
        for mutate in mutations:
            with self.subTest(mutation=mutate):
                def transform(method, response):
                    if method == 'thread/read':
                        mutate(response['result']['thread'])
                    return response
                connection = FakeConnection(transform)
                with self.assertRaises(transport.ResumeBlocked):
                    self.run_continue(connection)
                self.assert_no_start(connection)

    def test_recheck_after_resume_blocks_checkpoint_change(self):
        reads = 0
        def transform(method, response):
            nonlocal reads
            if method == 'thread/read':
                reads += 1
                if reads == 2:
                    response['result']['thread']['turns'][-1]['id'] = 'changed'
            return response
        connection = FakeConnection(transform)
        with self.assertRaises(transport.ResumeBlocked):
            self.run_continue(connection)
        self.assert_no_start(connection)

    def test_server_requests_and_active_events_are_never_answered(self):
        for notification in [
            {'id': 90, 'method': 'item/commandExecution/requestApproval', 'params': {}},
            {'method': 'thread/status/changed', 'params': {'threadId': THREAD, 'status': {'type': 'active', 'activeFlags': ['waitingOnApproval']}}},
            {'method': 'turn/started', 'params': {'threadId': THREAD}},
        ]:
            def transform(method, response):
                return [notification, response] if method == 'thread/read' else response
            connection = FakeConnection(transform)
            with self.assertRaises(transport.ResumeBlocked):
                self.run_continue(connection)
            self.assert_no_start(connection)
            self.assertFalse(any(x.get('id') == 90 for x in connection.sent))

    def test_activity_queued_after_final_read_blocks_before_send(self):
        reads = 0

        def transform(method, response):
            nonlocal reads
            if method == 'thread/read':
                reads += 1
                if reads == 2:
                    return [response, {'method': 'turn/started', 'params': {'threadId': THREAD}}]
            return response

        connection = FakeConnection(transform)
        with self.assertRaises(transport.ResumeBlocked):
            self.run_continue(connection)
        self.assert_no_start(connection)

    def test_idle_notification_queued_after_final_read_allows_send(self):
        reads = 0

        def transform(method, response):
            nonlocal reads
            if method == 'thread/read':
                reads += 1
                if reads == 2:
                    return [response, {'method': 'thread/status/changed', 'params': {
                        'threadId': THREAD, 'status': {'type': 'idle'},
                    }}]
            return response

        self.assertEqual(self.run_continue(FakeConnection(transform)), 'turn-new')

    def test_accepts_new_turn_when_daemon_reports_activity_while_sending(self):
        def transform(method, response):
            if method == 'turn/start':
                return [{'method': 'turn/started', 'params': {'threadId': THREAD}}, response]
            return response

        self.assertEqual(self.run_continue(FakeConnection(transform)), 'turn-new')

    def test_waits_for_new_input_to_appear_in_history_without_resending(self):
        returned_empty_history = False

        def transform(method, response):
            nonlocal returned_empty_history
            if method == 'thread/read' and len(response['result']['thread']['turns']) > 1 and not returned_empty_history:
                returned_empty_history = True
                response['result']['thread']['turns'][-1]['items'] = []
            return response

        connection = FakeConnection(transform)
        with patch.object(transport.time, 'sleep'):
            self.assertEqual(self.run_continue(connection), 'turn-new')
        self.assertTrue(returned_empty_history)
        self.assertEqual(sum(x['method'] == 'turn/start' for x in connection.sent), 1)

    def test_start_reply_does_not_confirm_input_appended_to_another_turn(self):
        def transform(method, response):
            if method == 'thread/read' and len(response['result']['thread']['turns']) > 1:
                response['result']['thread']['turns'][-1] = continuation_turn(user_message('Desktop message'))
            return response

        connection = FakeConnection(transform)
        with self.assertRaises(transport.DeliveryUnknown):
            self.run_continue(connection)
        self.assertEqual(sum(x['method'] == 'turn/start' for x in connection.sent), 1)

    def test_lost_send_and_reply_are_unknown_and_never_retried(self):
        for connection in [FakeConnection(fail_send=True), FakeConnection(lambda method, response: [] if method == 'turn/start' else response)]:
            with self.assertRaises(transport.DeliveryUnknown):
                self.run_continue(connection)
            self.assertEqual(sum(x.get('method') == 'turn/start' for x in connection.sent), 1)

    def test_rejected_or_malformed_start_reply_remains_unknown(self):
        for reply in [{'error': {'message': 'Rejected'}}, {'result': {}}, {'result': {'turn': {'id': '../bad'}}}]:
            def transform(method, response):
                return dict(reply, id=response['id']) if method == 'turn/start' else response
            with self.assertRaises(transport.DeliveryUnknown):
                self.run_continue(FakeConnection(transform))

    def test_connection_failure_is_blocked(self):
        with patch.object(transport, 'unix_connect', side_effect=OSError('Unavailable')):
            with self.assertRaises(transport.ResumeBlocked):
                transport.continue_task('/daemon.sock', THREAD, CWD, CHECKPOINT, EVENT)

    def test_invalid_inputs_never_connect(self):
        for args in [(THREAD, '/a/../b', CHECKPOINT, EVENT), ('../thread', CWD, CHECKPOINT, EVENT),
                     (THREAD, CWD, None, EVENT), (THREAD, CWD, CHECKPOINT, 'not-a-uuid')]:
            with patch.object(transport, 'unix_connect') as connect:
                with self.assertRaises(transport.ResumeBlocked):
                    transport.continue_task('/daemon.sock', *args)
                connect.assert_not_called()

    def test_checkpoint_returns_only_parked_turn(self):
        connection = FakeConnection()
        with patch.object(transport, 'unix_connect', return_value=connection):
            self.assertEqual(transport.checkpoint_task('/daemon.sock', THREAD, CWD, EVENT), CHECKPOINT)
        self.assert_no_start(connection)

    def test_exact_unloaded_checkpoint_can_be_resumed_and_rechecked(self):
        reads = 0

        def transform(method, response):
            nonlocal reads
            if method == 'thread/read':
                reads += 1
                if reads == 1:
                    response['result']['thread']['status'] = {'type': 'notLoaded'}
            return response

        connection = FakeConnection(transform)
        with patch.object(transport, 'unix_connect', return_value=connection):
            self.assertEqual(transport.checkpoint_task('/daemon.sock', THREAD, CWD, EVENT), CHECKPOINT)
        self.assert_no_start(connection)
        reads = 0
        self.assertEqual(self.run_continue(FakeConnection(transform)), 'turn-new')

    def test_reconcile_requires_actual_exact_user_input(self):
        exact = transport.marker(EVENT) + '\n' + transport.INSTRUCTIONS
        for item, expected in [
            (user_message(exact), 'turn-found'),
            ({'type': 'agentMessage', 'text': exact}, None),
            ({'type': 'userMessage', 'content': [{'type': 'text', 'text': 'quoted ' + exact}]}, None),
            ({'type': 'userMessage', 'content': [{'type': 'text', 'text': exact + ' extra'}]}, None),
        ]:
            def transform(method, response):
                if method == 'thread/read':
                    response['result']['thread']['turns'].append({'id': 'turn-found', 'status': 'inProgress', 'items': [item]})
                return response
            connection = FakeConnection(transform)
            with patch.object(transport, 'unix_connect', return_value=connection):
                self.assertEqual(transport.reconcile('/daemon.sock', THREAD, CWD, EVENT), expected)
            self.assert_no_start(connection)
            self.assertNotIn('thread/resume', [x.get('method') for x in connection.sent])

    def test_reconcile_requires_continuation_immediately_after_its_parked_turn(self):
        for preceding, continuation in [
            ([], continuation_turn(user_message('Desktop message'))),
            ([{'id': 'turn-desktop', 'status': 'completed', 'items': [user_message('Desktop message')]}],
             continuation_turn()),
        ]:
            def transform(method, response):
                if method == 'thread/read':
                    response['result']['thread']['turns'].extend([*preceding, continuation])
                return response

            connection = FakeConnection(transform)
            with patch.object(transport, 'unix_connect', return_value=connection):
                with self.assertRaises(transport.ResumeBlocked):
                    transport.reconcile('/daemon.sock', THREAD, CWD, EVENT)
            self.assert_no_start(connection)

    def test_reconcile_ambiguous_or_incomplete_history_is_blocked(self):
        for incomplete in [False, True]:
            def transform(method, response):
                if method == 'thread/read':
                    item = {'type': 'userMessage', 'content': [{'type': 'text', 'text': transport.marker(EVENT) + '\n' + transport.INSTRUCTIONS}]}
                    response['result']['thread']['turns'] = [
                        {'id': 'turn-a', 'itemsView': 'summary' if incomplete else 'full', 'items': [item]},
                        {'id': 'turn-b', 'items': [item]},
                    ]
                return response
            with patch.object(transport, 'unix_connect', return_value=FakeConnection(transform)):
                with self.assertRaises(transport.ResumeBlocked):
                    transport.reconcile('/daemon.sock', THREAD, CWD, EVENT)


class BridgeTests(unittest.TestCase):
    binding = {'thread_id': THREAD, 'cwd': CWD}

    def test_dispatch_fixed_binding_and_unknown_fields(self):
        for request in [
            {'action': 'continue', 'thread_id': 'other', 'cwd': CWD},
            {'action': 'continue', 'thread_id': THREAD, 'cwd': CWD, 'prompt': 'arbitrary input'},
            {'action': 'other', **self.binding}, [],
        ]:
            with self.assertRaises(transport.ResumeBlocked):
                transport._dispatch(request, self.binding, '/daemon.sock')

    def test_checkpoint_dispatch(self):
        with patch.object(transport, 'checkpoint_task', return_value=CHECKPOINT) as checkpoint:
            self.assertEqual(transport._dispatch({'action': 'checkpoint', **self.binding, 'event_id': EVENT}, self.binding, '/daemon.sock'), CHECKPOINT)
            checkpoint.assert_called_once_with('/daemon.sock', THREAD, CWD, EVENT)

    def test_peer_uid_and_bounded_json_errors_return_no_details(self):
        class Peer:
            def __init__(self, uid, data):
                self.uid, self.data, self.output = uid, data, None
            def settimeout(self, timeout):
                pass
            def getsockopt(self, *args):
                return struct.pack('3i', 123, self.uid, 123)
            def recv(self, limit):
                chunk, self.data = self.data[:limit], self.data[limit:]
                return chunk
            def sendall(self, value):
                self.output = json.loads(value)
        for uid, data in [(99, b'{}\n'), (42, b'{}\n{}\n'), (42, b'a' * 4097), (42, b'bad\n')]:
            peer = Peer(uid, data)
            with patch.object(transport, '_dispatch') as dispatch:
                transport._handle_peer(peer, 42, self.binding, '/daemon.sock')
                self.assertEqual(peer.output, {'error': 'blocked'})
                dispatch.assert_not_called()


if __name__ == '__main__':
    unittest.main()
