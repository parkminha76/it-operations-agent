import json
import threading
import unittest
import io
import subprocess
import sys
from unittest.mock import patch
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from evaluation_cli import MCPClient, EvaluationError, evaluate


def tool_call(name, arguments):
    return {'role': 'assistant', 'content': None, 'tool_calls': [
        {'id': 'call1', 'type': 'function', 'function': {
            'name': name, 'arguments': json.dumps(arguments)}}]}


class EvaluationCLITests(unittest.TestCase):
    def setUp(self):
        self.requests = []
        self.sse = False
        owner = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_POST(self):
                payload = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
                owner.requests.append((dict(self.headers), payload))
                method = payload['method']
                if method == 'notifications/initialized':
                    self.send_response(202)
                    self.end_headers()
                    return
                if method == 'initialize':
                    result = {'protocolVersion': '2025-11-25', 'capabilities': {}}
                elif method == 'tools/list':
                    name = 'submit_answer' if payload['params'].get('cursor') else 'inspect_config'
                    result = {'tools': [{'name': name, 'inputSchema': {'type': 'object'},
                                         'description': 'test tool'}]}
                    if name == 'inspect_config':
                        result['nextCursor'] = 'page2'
                else:
                    result = {'content': [{'type': 'text', 'text': '{"effective": "production"}'}]}
                body = json.dumps({'jsonrpc': '2.0', 'id': payload['id'], 'result': result})
                if owner.sse:
                    body = ': keepalive\n\ndata: ' + body + '\n\n'
                self.send_response(200)
                self.send_header('Content-Type', 'text/event-stream' if owner.sse else 'application/json')
                self.send_header('Mcp-Session-Id', 'session-test')
                self.end_headers()
                self.wfile.write(body.encode())

        self.server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.client = MCPClient('http://127.0.0.1:' + str(self.server.server_port), 'test-token')

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join()

    def test_general_investigation_then_single_submission(self):
        turns = iter([tool_call('inspect_config', {}),
                      tool_call('submit_answer', {'answer': {'effective': 'production'}})])
        def complete(messages, tools):
            self.assertEqual({t['function']['name'] for t in tools}, {'inspect_config', 'submit_answer'})
            return next(turns)
        answer = evaluate('설정 계층을 조사하고 JSON으로 제출하세요.', self.client, complete)
        self.assertEqual(answer, {'effective': 'production'})
        sent = [p for _, p in self.requests if p['method'] == 'tools/call']
        self.assertEqual([p['params']['name'] for p in sent], ['inspect_config', 'submit_answer'])
        for headers, payload in self.requests:
            headers = {key.lower(): value for key, value in headers.items()}
            self.assertEqual(headers['authorization'], 'Bearer test-token')
            if payload['method'] != 'initialize':
                self.assertEqual(headers['mcp-session-id'], 'session-test')
                self.assertEqual(headers['mcp-protocol-version'], '2025-11-25')
        with self.assertRaises(EvaluationError):
            self.client.call('submit_answer', {'answer': {}})
        with self.assertRaises(EvaluationError):
            self.client.call('git', {})

    def test_sse_and_invalid_submission(self):
        self.sse = True
        self.client.connect()
        with self.assertRaises(EvaluationError):
            self.client.call('submit_answer', {'answer': 'plain text'})
        self.assertFalse(self.client.submitted)
        self.client.call('submit_answer', {'answer': {}})
        self.assertTrue(self.client.submitted)

    def test_new_conversation_and_no_text_only_success(self):
        seen = []
        def complete(messages, tools):
            seen.append(len(messages))
            return {'content': '답변만 반환'}
        with self.assertRaises(EvaluationError):
            evaluate('문항', self.client, complete, max_turns=1)
        self.assertEqual(seen, [2])
        self.assertFalse(self.client.submitted)

    def test_lost_submission_response_is_never_retried(self):
        self.client.connect()
        def fail(*args, **kwargs):
            raise TimeoutError()
        self.client.rpc = fail
        with self.assertRaises(TimeoutError):
            self.client.call('submit_answer', {'answer': {}})
        with self.assertRaises(EvaluationError):
            self.client.call('submit_answer', {'answer': {}})


class EntrypointTests(unittest.TestCase):
    def test_stdin_and_argument_each_create_new_client(self):
        import cli
        for argv, stdin, expected in [(['cli.py'], 'stdin 문항', 'stdin 문항'),
                                      (['cli.py', '인자 문항'], '', '인자 문항')]:
            with patch.object(sys, 'argv', argv), patch.object(sys, 'stdin', io.StringIO(stdin)), \
                    patch.object(sys, 'stdout', io.StringIO()) as output, \
                    patch.object(cli, 'load_dotenv'), patch.object(cli, 'MCPClient') as client, \
                    patch.object(cli, 'evaluate', return_value={'ok': True}) as run:
                self.assertEqual(cli.main(), 0)
                client.assert_called_once()
                self.assertEqual(run.call_args.args[0], expected)
                self.assertTrue(json.loads(output.getvalue())['submitted'])

    def test_import_does_not_load_repository_or_ui_modules(self):
        result = subprocess.run([sys.executable, '-c',
            'import cli, sys; assert not ({"agent", "ui", "runbooks", "write_actions"} & set(sys.modules))'],
            capture_output=True, timeout=10)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_empty_stdin_exits_without_server(self):
        result = subprocess.run([sys.executable, 'cli.py'], input='', text=True,
                                encoding='utf-8', capture_output=True, timeout=10)
        self.assertEqual(result.returncode, 1)
        self.assertEqual(result.stdout, '')


if __name__ == '__main__':
    unittest.main()
