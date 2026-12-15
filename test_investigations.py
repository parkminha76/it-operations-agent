"""PR/CI/error runbooks, permission gates, pinned snapshots and log transport boundaries."""
import json
import unittest
import urllib.error
from email.message import Message
from unittest.mock import Mock, patch

from agent import ChatAgent
from audit import AuditStore
from investigations import download_job_log
from test_runbooks import plan, Model

HEAD, BASE = 'a'*40, 'b'*40
POLICY = {'mode':'selected','allow_paths':['src/**','tests/**','.github/workflows/**','logs/**'],
          'allow_diffs':True,'allow_issue_text':True,'allow_review_text':True,'allow_ci_logs':True,'allow_error_logs':True}
LOG = 'File "src/login.py", line 2\nValueError: login failed\nRAW_LOG_SENTINEL'


class GitHubFixture:
    repo, token = 'company/project', 'fake-github-token'

    def __init__(self):
        self.calls, self.pr_reads, self.ci_reads = [], 0, 0
        self.changed_pr = self.changed_attempt = self.no_failure = self.wrong_job = False
        self.test_files = True

    def pr(self):
        self.pr_reads += 1
        return {'number':42,'head':{'sha': 'c'*40 if self.changed_pr and self.pr_reads >= 4 else HEAD,'ref':'feature/login'},
                'base':{'sha':BASE,'ref':'main'},'state':'open','html_url':'https://github.com/company/project/pull/42',
                'title':'PR_TITLE_SENTINEL','body':'PR_BODY_SENTINEL','changed_files':1}

    def ci(self):
        self.ci_reads += 1
        return {'id':123,'head_sha':HEAD,'head_branch':'feature/login','run_attempt':2 if self.changed_attempt and self.ci_reads > 1 else 1,
                'path':'.github/workflows/ci.yml','status':'completed','conclusion':'failure',
                'html_url':'https://github.com/company/project/actions/runs/123'}

    def get(self, endpoint='', **params):
        self.calls.append(('get', endpoint, params))
        if endpoint == '/pulls/42':
            return self.pr()
        if endpoint == '/pulls/42/files':
            return [{'filename':'src/login.py','status':'modified','patch':'+ raise ValueError("login failed")'}]
        if endpoint == '/issues/42/comments':
            return [{'body':'PR_CONVERSATION_SENTINEL','html_url':'https://github.com/company/project/pull/42#issuecomment-1'}]
        if endpoint == '/pulls/42/reviews':
            return [{'body':'PR_REVIEW_SENTINEL','state':'COMMENTED','commit_id':HEAD}]
        if endpoint == '/pulls/42/comments':
            return [{'body':'INLINE_SENTINEL','path':'src/login.py','line':2}, {'body':'PRIVATE_INLINE_SENTINEL','path':'private/secret.py'}]
        if endpoint == '/actions/runs':
            return {'workflow_runs':[] if self.no_failure else [self.ci()]}
        if endpoint == '/actions/runs/123':
            return self.ci()
        if endpoint == '/actions/runs/123/attempts/1/jobs':
            return {'total_count':1,'jobs':[{'id':456,'name':'test','head_sha':HEAD,'conclusion':'failure','status':'completed',
                                          'steps':[{'name':'pytest','number':3,'conclusion':'failure'}]}]}
        if endpoint == '/actions/jobs/456':
            return {'run_id':999 if self.wrong_job else 123,'head_sha':HEAD}
        raise AssertionError('unexpected endpoint: ' + endpoint)

    def run(self, action, **args):
        self.calls.append((action, args))
        if action == 'context':
            return {'target':self.repo,'branch':'main','ref':'main','sha':BASE,'file_scope':'GitHub commit'}
        if action == 'files':
            return {'paths':['src/login.py','.github/workflows/ci.yml','logs/error.log'] + (['tests/test_login.py'] if self.test_files else [])}
        raise AssertionError(action)

    def export_read(self, policy, path, ref):
        self.calls.append(('read', {'path':path,'ref':ref}))
        if path == 'logs/error.log':
            return {'text':LOG}
        return {'text':f'{path}\n1: login = True','url':f'https://github.com/{self.repo}/blob/{ref}/{path}'}

    def export_commit(self, policy, ref):
        self.calls.append(('commit', {'ref':ref}))
        return {'sha':ref,'files':[{'filename':'src/login.py','patch':'+ raise ValueError("login failed")'}]}


class InvestigationTests(unittest.TestCase):
    def agent(self, book, policy=None, log=''):
        selection = plan(book, ['github'])
        selection.update(pr_number=42 if book == 'pr_review' else 0, run_id=123 if book == 'ci_failure' else 0, log_path='')
        model = Model(selection)
        store = AuditStore(':memory:')
        self.addCleanup(store.close)
        agent = ChatAgent(github='company/project', api_key='fake-openai-key', transport=model,
                          policies={'github': POLICY if policy is None else policy}, audit_store=store)
        backend = GitHubFixture()
        agent.sources['github'] = backend
        return agent, backend, model

    def test_pr_requires_diff_comments_changed_code_and_tests_at_head(self):
        agent, backend, model = self.agent('pr_review')
        answer = agent.ask('PR #42 검토')
        self.assertEqual(agent.last_run['state'], '완료')
        reads = [args for action, *rest in backend.calls if action == 'read' for args in rest]
        self.assertEqual({x['path'] for x in reads}, {'src/login.py','tests/test_login.py'})
        self.assertTrue(all(x['ref'] == HEAD for x in reads))
        final = json.dumps(model.requests[-1], ensure_ascii=False)
        self.assertIn('PR_BODY_SENTINEL', final)
        self.assertIn('PR_REVIEW_SENTINEL', final)
        self.assertNotIn('PRIVATE_INLINE_SENTINEL', final)
        self.assertIn('머지·배포를 승인하지 않습니다', answer)

    def test_old_policy_does_not_implicitly_allow_review_text(self):
        old = {k:v for k,v in POLICY.items() if k not in ('allow_review_text','allow_ci_logs','allow_error_logs')}
        agent, backend, _ = self.agent('pr_review', old)
        self.assertIn('별도로 허용', agent.ask('PR #42 검토'))
        self.assertEqual(agent.last_run['state'], '부분 완료')
        self.assertFalse(any(c[0]=='get' and c[1].endswith('/reviews') for c in backend.calls))

    def test_pr_snapshot_change_prevents_final_answer(self):
        agent, backend, model = self.agent('pr_review')
        backend.changed_pr = True
        self.assertIn('조사 도중 변경', agent.ask('PR #42 검토'))
        self.assertEqual(agent.last_run['state'], '부분 완료')
        self.assertEqual(len(model.requests), 1)

    def test_missing_pr_number_asks_before_tools(self):
        agent, backend, model = self.agent('pr_review')
        model.selection['pr_number'] = 0
        self.assertIn('PR 번호', agent.ask('PR 검토해줘'))
        self.assertEqual(agent.last_run['state'], '확인 질문')
        self.assertFalse(backend.calls)

    def test_missing_tests_are_a_limit_not_a_claim_of_coverage(self):
        agent, backend, _ = self.agent('pr_review')
        backend.test_files = False
        answer = agent.ask('PR #42 검토')
        self.assertIn('테스트 후보를 찾지 못했습니다', answer)
        self.assertEqual(agent.last_run['state'], '완료')

    def test_ci_logs_diff_workflow_and_attempt_are_linked(self):
        agent, backend, model = self.agent('ci_failure')
        with patch('investigations.download_job_log', return_value=LOG):
            answer = agent.ask('CI 실행 123 실패 분석')
        self.assertEqual(agent.last_run['state'], '완료')
        self.assertTrue(any(c[0]=='commit' and c[1]['ref']==HEAD for c in backend.calls))
        self.assertTrue(any(c[0]=='read' and c[1]['path']=='.github/workflows/ci.yml' and c[1]['ref']==HEAD for c in backend.calls))
        self.assertIn('RAW_LOG_SENTINEL', json.dumps(model.requests[-1]))
        self.assertNotIn('RAW_LOG_SENTINEL', json.dumps(agent.audit.read_run(agent.run_id)))
        self.assertIn('원인 가설', answer)

    def test_ci_logs_disabled_do_not_download(self):
        agent, _, _ = self.agent('ci_failure', {**POLICY,'allow_ci_logs':False})
        with patch('investigations.download_job_log') as download:
            self.assertIn('별도로 허용', agent.ask('CI 123 실패 분석'))
            download.assert_not_called()
        self.assertEqual(agent.last_run['state'], '부분 완료')

    def test_ci_job_identity_mismatch_prevents_download(self):
        agent, backend, _ = self.agent('ci_failure')
        backend.wrong_job = True
        with patch('investigations.download_job_log') as download:
            agent.ask('CI 123 실패 분석')
            download.assert_not_called()
        self.assertEqual(agent.last_run['state'], '부분 완료')

    def test_ci_attempt_change_prevents_final_answer(self):
        agent, backend, model = self.agent('ci_failure')
        backend.changed_attempt = True
        with patch('investigations.download_job_log', return_value=LOG):
            self.assertIn('조사 도중 변경', agent.ask('CI 123 실패 분석'))
        self.assertEqual(len(model.requests), 1)

    def test_no_failed_run_does_not_invent_failure(self):
        agent, backend, model = self.agent('ci_failure')
        model.selection['run_id'] = 0
        backend.no_failure = True
        self.assertIn('찾지 못했습니다', agent.ask('최근 실패한 CI 분석'))
        self.assertEqual(len(model.requests), 1)

    def test_secret_at_start_of_long_ci_log_is_checked_before_tail_selection(self):
        agent, _, model = self.agent('ci_failure')
        with patch('investigations.download_job_log', return_value='sk-proj-012345678901234567890123456789\n' + 'normal\n'*5000 + LOG):
            self.assertIn('비밀정보', agent.ask('CI 123 실패 분석'))
        self.assertEqual(len(model.requests), 1)
        self.assertNotIn('sk-proj-', json.dumps(agent.audit.read_run(agent.run_id)))

    def test_error_log_is_not_in_router_or_audit_but_is_in_final_evidence(self):
        agent, backend, model = self.agent('error_investigation')
        agent.ask('오류 원인 분석', error_log=LOG)
        self.assertEqual(agent.last_run['state'], '완료')
        self.assertNotIn('RAW_LOG_SENTINEL', json.dumps(model.requests[0]))
        self.assertIn('RAW_LOG_SENTINEL', json.dumps(model.requests[-1]))
        self.assertNotIn('RAW_LOG_SENTINEL', json.dumps(agent.audit.read_run(agent.run_id)))
        self.assertTrue(any(c[0]=='read' and c[1]['path']=='src/login.py' for c in backend.calls))

    def test_error_evidence_missing_asks_without_reading(self):
        agent, backend, _ = self.agent('error_investigation')
        self.assertIn('오류 로그 입력', agent.ask('오류 원인 분석'))
        self.assertEqual(agent.last_run['state'], '확인 질문')
        self.assertFalse(backend.calls)

    def test_error_log_disabled_is_not_sent_even_with_attachment(self):
        agent, _, model = self.agent('error_investigation', {**POLICY,'allow_error_logs':False})
        self.assertIn('별도로 허용', agent.ask('오류 원인 분석', error_log=LOG))
        self.assertEqual(len(model.requests), 1)
        self.assertNotIn('RAW_LOG_SENTINEL', json.dumps(model.requests))

    def test_excluded_stack_file_cannot_be_replaced_by_unrelated_read(self):
        agent, _, _ = self.agent('error_investigation')
        self.assertIn('스택 파일', agent.ask('오류 원인 조사', error_log='File "private/secret.py", line 3\nValueError: failed'))
        self.assertEqual(agent.last_run['state'], '부분 완료')

    def test_error_log_file_uses_path_and_log_permissions(self):
        agent, _, model = self.agent('error_investigation')
        model.selection['log_path'] = 'logs/error.log'
        agent.ask('logs/error.log 오류 원인 분석')
        self.assertEqual(agent.last_run['state'], '완료')
        denied = {**POLICY,'exclude_paths':['logs/**']}
        agent, _, model = self.agent('error_investigation', denied)
        model.selection['log_path'] = 'logs/error.log'
        self.assertIn('전송 허용 범위', agent.ask('logs/error.log 오류 원인 분석'))
        self.assertEqual(len(model.requests), 1)

    def test_new_demos_use_same_state_machine(self):
        for question, expected in [('PR #42 변경 검토','pr_review'),('최근 실패한 CI 분석','ci_failure'),('오류 원인 조사','error_investigation')]:
            store = AuditStore(':memory:')
            self.addCleanup(store.close)
            agent = ChatAgent(demo=True, audit_store=store)
            agent.ask(question)
            self.assertEqual(agent.last_run['runbook'], expected)
            self.assertEqual(agent.last_run['state'], '완료')

    def test_demo_can_resume_pr_number_clarification(self):
        store = AuditStore(':memory:')
        self.addCleanup(store.close)
        agent = ChatAgent(demo=True, audit_store=store)
        self.assertIn('PR 번호', agent.ask('PR 변경 검토해줘'))
        agent.ask('#42')
        self.assertEqual(agent.last_run['runbook'], 'pr_review')
        self.assertEqual(agent.last_run['state'], '완료')


class LogTransportTests(unittest.TestCase):
    def fixture(self, location):
        repo = Mock(repo='company/project', token='github-token-do-not-forward')
        headers = Message()
        headers['Location'] = location
        redirect = urllib.error.HTTPError('https://api.github.com/logs',302,'redirect',headers,None)
        response = Mock()
        response.__enter__ = Mock(return_value=response)
        response.__exit__ = Mock(return_value=False)
        response.read.return_value = b'plain job log'
        opener = Mock()
        opener.open.side_effect = [redirect,response]
        return repo, opener

    def test_signed_download_does_not_receive_github_token(self):
        repo, opener = self.fixture('https://storage.blob.core.windows.net/logs?sig=signed-value')
        with patch('investigations.urllib.request.build_opener',return_value=opener):
            self.assertEqual(download_job_log(repo,456),'plain job log')
        first, second = [call.args[0] for call in opener.open.call_args_list]
        self.assertIn('Authorization', first.headers)
        self.assertNotIn('Authorization', second.headers)

    def test_untrusted_redirect_is_not_followed(self):
        repo, opener = self.fixture('http://127.0.0.1/private')
        with patch('investigations.urllib.request.build_opener',return_value=opener):
            with self.assertRaises(RuntimeError):
                download_job_log(repo,456)
        self.assertEqual(opener.open.call_count,1)

    def test_oversized_download_is_rejected(self):
        repo, opener = self.fixture('https://storage.blob.core.windows.net/logs')
        # Recreate a response explicitly rather than writing logs to a file.
        response = Mock()
        response.__enter__ = Mock(return_value=response)
        response.__exit__ = Mock(return_value=False)
        response.read.return_value = b'x'*(1024*1024+1)
        headers = Message(); headers['Location']='https://storage.blob.core.windows.net/logs'
        opener.open.side_effect = [urllib.error.HTTPError('url',302,'redirect',headers,None),response]
        with patch('investigations.urllib.request.build_opener',return_value=opener):
            with self.assertRaisesRegex(RuntimeError,'1MiB'):
                download_job_log(repo,456)


if __name__ == '__main__':
    unittest.main()
