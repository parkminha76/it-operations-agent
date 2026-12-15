"""Web boundary tests: HTTP, credential handling and concurrent chat lifecycle."""
import json
import re
import threading
import tempfile
import time
import unittest
import urllib.error
import urllib.request
from unittest.mock import patch

from ui import Workspace, make_server


class WorkspaceTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        with patch('ui.os.environ', {'OPENAI_API_KEY': '', 'GITHUB_TOKEN': ''}):
            self.workspace = Workspace(data_dir=self.temp.name)
        self.addCleanup(self.workspace.audit.close)

    def test_credentials_never_returned_and_blank_preserves_them(self):
        state = self.workspace.mutate('/api/settings', {'api_key': 'private-key', 'github_token': 'private-token', 'model': 'test-model'})
        self.assertTrue(state['settings']['has_api_key'])
        self.assertNotIn('private-key', json.dumps(state))
        self.assertNotIn('private-token', json.dumps(state))
        self.workspace.mutate('/api/settings', {'api_key': '', 'github_token': ''})
        self.assertEqual(self.workspace.api_key, 'private-key')
        state = self.workspace.mutate('/api/settings', {'clear_api_key': True, 'clear_github_token': True})
        self.assertFalse(state['settings']['has_api_key'])
        self.assertFalse(state['settings']['has_github_token'])

    def test_invalid_settings_are_atomic(self):
        with self.assertRaises(ValueError):
            self.workspace.mutate('/api/settings', {'api_key': 'must-not-save', 'github_token': []})
        self.assertEqual(self.workspace.api_key, '')

    def test_repository_selection_resets_conversation(self):
        state = self.workspace.mutate('/api/repos', {'kind': 'github', 'target': 'one/project'})
        first = state['repos'][0]['id']
        self.workspace.messages.append({'role': 'user', 'text': 'old conversation'})
        state = self.workspace.mutate('/api/repos', {'kind': 'github', 'target': 'two/project'})
        self.assertEqual(len(state['repos']), 2)
        self.assertEqual(sum(r['selected'] for r in state['repos']), 1)
        self.assertEqual(state['messages'], [])
        state = self.workspace.mutate('/api/select', {'id': first})
        self.assertTrue(state['repos'][0]['selected'])
        state = self.workspace.mutate('/api/remove', {'id': first})
        self.assertEqual(len(state['repos']), 1)
        with self.assertRaises(ValueError):
            self.workspace.mutate('/api/repos', {'kind': 'github', 'target': 'two/project'})

    def test_policy_is_default_deny_persistent_and_resets_chat(self):
        state = self.workspace.mutate('/api/repos', {'kind':'github', 'target':'one/project'})
        repo = state['repos'][0]
        self.assertEqual(repo['policy']['mode'], 'metadata')
        self.assertFalse(repo['policy']['allow_diffs'])
        self.workspace.messages.append({'role':'assistant','text':'old-code'})
        state = self.workspace.mutate('/api/policy', {'id':repo['id'], 'policy': {
            'mode':'selected','allow_paths':['src/**'],'exclude_paths':['src/private/**'],'allow_diffs':True}})
        self.assertEqual(state['messages'], [])
        self.assertIsNone(self.workspace.agent)
        restarted = Workspace(data_dir=self.temp.name)
        try:
            state = restarted.mutate('/api/repos', {'kind':'github','target':'one/project'})
            self.assertEqual(state['repos'][0]['policy']['allow_paths'], ['src/**'])
            self.assertTrue(state['repos'][0]['policy']['allow_diffs'])
        finally:
            restarted.audit.close()

    def test_inflight_chat_locks_mutations_and_reports_failures(self):
        entered, release, finished = threading.Event(), threading.Event(), threading.Event()
        def answer(question, progress):
            entered.set()
            progress('조회 중')
            release.wait(3)
            raise RuntimeError('테스트 연결 실패')
        self.workspace.agent = unittest.mock.Mock()
        self.workspace.agent.ask.side_effect = answer
        original = self.workspace.answer
        def tracked(question, error_log=''):
            try:
                original(question, error_log)
            finally:
                finished.set()
        with patch.object(self.workspace, 'answer', side_effect=tracked):
            state = self.workspace.mutate('/api/chat', {'question': '최근 커밋?'})
            self.assertTrue(state['busy'])
            self.assertTrue(entered.wait(3))
            with self.assertRaises(ValueError):
                self.workspace.mutate('/api/reset', {})
            release.set()
            self.assertTrue(finished.wait(3))
        state = self.workspace.snapshot()
        self.assertFalse(state['busy'])
        self.assertEqual(state['messages'][-1], {'role': 'error', 'text': '테스트 연결 실패'})


class HTTPTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.temp = tempfile.TemporaryDirectory()
        cls.server = make_server(0, demo=True, data_dir=cls.temp.name)
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()
        cls.base = f'http://127.0.0.1:{cls.server.server_port}'
        cls.opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        with cls.opener.open(cls.base, timeout=5) as response:
            cls.html = response.read().decode('utf-8-sig')
        cls.token = re.search(r'name="session-token" content="([^"]+)"', cls.html)[1]

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        cls.thread.join(3)
        cls.server.workspace.audit.close()
        cls.temp.cleanup()

    def fetch(self, path, data=None, authorized=True, **headers):
        if authorized:
            headers['X-Session-Token'] = self.token
        if data is not None:
            headers['Content-Type'] = 'application/json'
        request = urllib.request.Request(self.base + path, headers=headers, data=None if data is None else json.dumps(data).encode())
        return self.opener.open(request, timeout=5)

    def wait_idle(self):
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline:
            with self.fetch('/api/state') as response:
                state = json.load(response)
            if not state['busy']:
                return state
            time.sleep(0.03)
        self.fail('실행이 15초 안에 종료되지 않았습니다')

    def test_page_and_static_assets(self):
        self.assertIn('저장소 채팅', self.html)
        self.assertIn('id="open-help"', self.html)
        self.assertIn('지원 기능과 질문 예시', self.html)
        self.assertIn('승인 후 GitHub에 반영하기', self.html)
        self.assertNotIn('__SESSION_TOKEN__', self.html)
        with self.fetch('/api/state') as response:
            self.assertEqual(json.load(response)['ui_version'], 3)
        for path in ('/style.css', '/app.js'):
            with self.fetch(path) as response:
                self.assertEqual(response.status, 200)
                self.assertIn("frame-ancestors 'none'", response.headers['Content-Security-Policy'])
                self.assertEqual(response.headers['Cache-Control'], 'no-store')

    def test_service_error_reaches_http_and_chat_without_secrets(self):
        from errors import ServiceError
        error = ServiceError('GitHub', 'permission', '토큰 읽기 권한과 조직 승인을 확인하세요.', 403)
        with patch.object(self.server.workspace, 'mutate', side_effect=error):
            with self.assertRaises(urllib.error.HTTPError) as caught:
                self.fetch('/api/repos', {'kind': 'github', 'target': 'a/b'})
        self.assertEqual(caught.exception.code, 502)
        body = json.load(caught.exception)
        self.assertEqual(body['error_code'], 'permission')
        self.assertIn('권한', body['error'])
        with patch('agent.ChatAgent.ask', side_effect=error):
            self.fetch('/api/reset', {}).close()
            self.fetch('/api/chat', {'question': '최근 커밋?'}).close()
            state = self.wait_idle()
        self.assertIn('[permission]', state['messages'][-1]['text'])
        self.assertIn('조직 승인', state['error'])

    def test_cross_site_and_unauthenticated_requests_blocked(self):
        for path, headers in (('/api/state', {}), ('/api/state', {'X-Session-Token': self.token, 'Origin': 'https://evil.example'}), ('/', {'Host': 'evil.example'})):
            with self.assertRaises(urllib.error.HTTPError) as caught:
                self.fetch(path, authorized=False, **headers)
            self.assertEqual(caught.exception.code, 403)

    def test_no_arbitrary_file_serving(self):
        with self.assertRaises(urllib.error.HTTPError) as caught:
            self.fetch('/agent.py')
        self.assertEqual(caught.exception.code, 404)

    def test_audit_endpoints_require_auth_and_database_is_not_served(self):
        for path in ('/api/runs', '/api/runs/' + '0'*36):
            with self.assertRaises(urllib.error.HTTPError) as caught:
                self.fetch(path, authorized=False)
            self.assertEqual(caught.exception.code, 403)
        with self.assertRaises(urllib.error.HTTPError) as caught:
            self.fetch('/data/audit.sqlite3')
        self.assertEqual(caught.exception.code, 404)
        with self.fetch('/api/runs') as response:
            self.assertIn('runs', json.load(response))

    def test_json_validation_and_demo_state(self):
        with self.assertRaises(urllib.error.HTTPError) as caught:
            self.fetch('/api/chat', {'question': ''})
        self.assertEqual(caught.exception.code, 400)
        with self.fetch('/api/state') as response:
            self.assertTrue(json.load(response)['settings']['demo'])

    def test_write_preview_requires_explicit_approval_and_verifies_result(self):
        self.fetch('/api/reset',{}).close()
        self.fetch('/api/chat',{'question':'로그인 오류 이슈 생성해줘'}).close()
        state=self.wait_idle()
        action=state['action']
        self.assertEqual(state['run']['state'],'승인 대기')
        self.assertEqual(action['state'],'prepared')
        self.assertEqual(len(self.server.workspace.approval_service.repo.issues),1)
        with self.assertRaises(urllib.error.HTTPError) as denied:
            self.fetch('/api/actions/approve',{'id':action['id'],'digest':action['digest']},authorized=False)
        self.assertEqual(denied.exception.code,403)
        with self.assertRaises(urllib.error.HTTPError):
            self.fetch('/api/actions/approve',{'id':action['id'],'digest':action['digest'],'body':'tamper'})
        self.fetch('/api/actions/approve',{'id':action['id'],'digest':action['digest']}).close()
        state=self.wait_idle()
        self.assertEqual(state['action']['state'],'completed')
        self.assertEqual(state['run']['state'],'반영 확인')
        self.assertIn('실제 GitHub 변경 없음',state['messages'][-1]['text'])
        with self.assertRaises(urllib.error.HTTPError):
            self.fetch('/api/actions/approve',{'id':action['id'],'digest':action['digest']})
        with self.fetch('/api/runs/'+state['run']['id']) as response:
            detail=json.load(response)
        self.assertEqual(detail['action']['state'],'completed')
        self.assertNotIn(action['params']['body'],json.dumps(detail,ensure_ascii=False))
        self.fetch('/api/reset',{}).close()

    def test_new_chat_cancels_pending_approval_and_old_id_is_invalid(self):
        self.fetch('/api/reset',{}).close()
        self.fetch('/api/chat',{'question':'CI 실행 ID 123의 실패 작업 재실행 처리안'}).close()
        state=self.wait_idle()
        action=state['action']
        self.assertEqual(action['state'],'prepared')
        with self.assertRaises(urllib.error.HTTPError):
            self.fetch('/api/chat',{'question':'승인해줘'})
        self.fetch('/api/reset',{}).close()
        with self.assertRaises(urllib.error.HTTPError):
            self.fetch('/api/actions/approve',{'id':action['id'],'digest':action['digest']})
        self.assertEqual(self.server.workspace.audit.action_read(action['id'])['state'],'cancelled')

    def test_chat_returns_runbook_execution_record(self):
        with self.fetch('/api/chat', {'question': '최근 커밋에서 뭐가 바뀌었어?'}) as response:
            self.assertEqual(response.status, 200)
        state = self.wait_idle()
        self.assertFalse(state['busy'])
        self.assertEqual(state['run']['runbook'], 'recent_changes')
        self.assertEqual(state['run']['state'], '완료')
        self.assertIn('commit_details', [step['step'] for step in state['run']['steps']])
        self.assertIn('런북:', state['messages'][-1]['text'])
        self.assertNotIn('api_key', state['run'])

    def test_routing_clarification_followup_and_out_of_scope(self):
        for question, expected in [('이거 확인해줘', '확인 질문'), ('최근 커밋 변경이요', '완료'), ('오늘 날씨는?', '지원 범위 밖')]:
            with self.fetch('/api/chat', {'question': question}) as response:
                self.assertEqual(response.status, 200)
            state = self.wait_idle()
            self.assertFalse(state['busy'])
            self.assertEqual(state['run']['state'], expected)
            self.assertEqual(state['messages'][-2]['text'], question)
            if expected != '완료':
                self.assertEqual(state['run']['tool_calls'], 0)
                self.assertEqual(state['run']['steps'], [])
        self.assertIn('대신 다음 질문', state['messages'][-1]['text'])

    def test_new_workflows_and_error_attachment_are_available_over_chat_api(self):
        for question, expected in [('PR #42 변경 검토', 'pr_review'), ('최근 실패한 CI 분석', 'ci_failure'), ('오류 원인 조사', 'error_investigation')]:
            with self.fetch('/api/chat', {'question':question, 'error_log':'ATTACHED_LOG_NOT_FOR_AUDIT'}) as response:
                self.assertEqual(response.status,200)
            state = self.wait_idle()
            self.assertEqual(state['run']['runbook'], expected)
            self.assertEqual(state['run']['state'], '완료')
            with self.fetch('/api/runs/' + state['run']['id']) as response:
                self.assertNotIn('ATTACHED_LOG_NOT_FOR_AUDIT', json.dumps(json.load(response)))

    def test_error_attachment_is_bounded_and_typed(self):
        for value in ('x'*32001, ['log']):
            with self.assertRaises(urllib.error.HTTPError) as caught:
                self.fetch('/api/chat', {'question':'오류 원인 조사','error_log':value})
            self.assertEqual(caught.exception.code,400)


if __name__ == '__main__':
    unittest.main()
