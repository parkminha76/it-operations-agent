import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest

from agent import ChatAgent, LocalRepo
from audit import AuditStore
from security import ExportGuard, TransmissionBlocked
from test_runbooks import Model, plan
from test_runbooks import message
from types import SimpleNamespace
import change_analysis
import test_investigations


POLICY = {'mode':'selected', 'allow_paths':['src/**','tests/**'], 'allow_diffs':True, 'allow_error_logs':True,
          'allow_issue_text':True}
LOG = 'File "src/auth.py", line 3\nAssertionError: expected 500 but got 401'


class ChangeAnalysisTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.git('init', '-b', 'main')
        self.git('config', 'user.name', 'Test')
        self.git('config', 'user.email', 'test@example.invalid')
        self.git('config', 'commit.gpgsign', 'false')
        (self.root/'src').mkdir()
        (self.root/'tests').mkdir()
        (self.root/'src/auth.py').write_text('def authenticate(user):\n    if not user:\n        return 500\n    return 200\n')
        (self.root/'src/routes.py').write_text('from auth import authenticate\ndef endpoint(user):\n    return authenticate(user)\n')
        (self.root/'tests/test_auth.py').write_text('from auth import authenticate\ndef test_success():\n    assert authenticate("user") == 200\n')
        self.commit('initial', '2026-12-13T10:00:00+00:00')
        (self.root/'src/auth.py').write_text('def authenticate(user):\n    if not user:\n        return 401\n    return 200\n')
        self.changed = self.commit('change failure response', '2026-12-14T10:00:00+00:00')
        (self.root/'src/later.py').write_text('AFTER_INCIDENT = True\n')
        self.later = self.commit('after incident', '2026-12-15T10:00:00+00:00')

    def git(self, *args, env=None):
        return subprocess.run(['git','-C',str(self.root),*args], env=env, capture_output=True,
                              text=True, check=True).stdout.strip()

    def commit(self, title, date):
        self.git('add', '.')
        self.git('commit', '-m', title, env=dict(os.environ, GIT_AUTHOR_DATE=date, GIT_COMMITTER_DATE=date))
        return self.git('rev-parse','HEAD')

    def agent(self, book, **kwargs):
        selection = {**plan(book), 'pr_number':0, 'run_id':0, 'log_path':'', 'incident_at':'', **kwargs}
        model = Model(selection)
        store = AuditStore(':memory:')
        self.addCleanup(store.close)
        agent = ChatAgent(local=str(self.root), api_key='fake', transport=model,
                          policies={'local':POLICY}, audit_store=store)
        return agent, model

    def test_incident_excludes_later_commit_and_links_stack(self):
        agent, model = self.agent('incident_trace', count=3, incident_at='2026-12-14T12:00:00+00:00')
        answer = agent.ask('2026-12-14T12:00:00+00:00 장애 이전 변경을 추적해줘', error_log=LOG)
        self.assertEqual(agent.last_run['state'], '완료', answer)
        commits = [row['args']['ref'] for row in agent.last_run['trace'] if row['action']=='commit']
        self.assertIn(self.changed, commits)
        self.assertNotIn(self.later, commits)
        final = json.dumps(model.requests[-1], ensure_ascii=False)
        self.assertIn('stack_changed_paths', final)
        self.assertIn('src/auth.py', final)
        self.assertIn('원인 확정이 아닙니다', answer)

    def test_incident_missing_evidence_or_boundary_queries_nothing(self):
        for kwargs, log, fragment in [({}, LOG, '장애 발생 시각'),
                                      ({'incident_at':'2026-12-14T12:00:00'}, LOG, '시간대'),
                                      ({'incident_at':'2026-12-14T12:00:00Z'}, '', '오류 로그')]:
            agent, _ = self.agent('incident_trace', **kwargs)
            self.assertIn(fragment, agent.ask('장애 변경 추적 ' + kwargs.get('incident_at',''), error_log=log))
            self.assertEqual(agent.last_run['trace'], [])

    def test_incident_no_older_candidates_stops_without_final_model(self):
        agent, model = self.agent('incident_trace', incident_at='2020-01-01T00:00:00Z')
        self.assertIn('이전 후보가 없습니다', agent.ask('2020-01-01T00:00:00Z 장애 변경 추적', error_log=LOG))
        self.assertEqual(len(model.requests), 1)

    def test_incident_explicit_sha_survives_model_omission(self):
        agent, _ = self.agent('incident_trace')
        answer = agent.ask(f'배포 커밋 SHA {self.changed}에서 장애 추적',error_log=LOG)
        self.assertEqual(agent.last_run['state'], '완료',answer)
        self.assertEqual(agent.last_run['parameters']['refs']['local'],self.changed)

    def test_unsupported_incident_timestamp_claim_is_repaired_once(self):
        agent, model = self.agent('incident_trace')
        attempts = []
        def transport(url, token, data):
            if 'response_format' in data:
                return model(url,token,data)
            attempts.append(data)
            return message('장애 시각: 2026-12-15T10:00:00Z' if len(attempts)==1 else '장애 시각은 미제공입니다. 변경은 원인 후보이며 재현이 필요합니다.')
        agent.transport = transport
        answer = agent.ask(f'커밋 {self.changed}에서 장애 변경 추적',error_log=LOG)
        self.assertEqual(agent.last_run['state'],'완료',answer)
        self.assertEqual(len(attempts),2)
        self.assertIn('미제공',answer)

    def test_repeated_bad_answer_fails_closed(self):
        agent, model = self.agent('incident_trace')
        def transport(url, token, data):
            return model(url,token,data) if 'response_format' in data else message('장애 시각: 2026-12-15T10:00:00Z')
        agent.transport = transport
        answer = agent.ask(f'커밋 {self.changed}에서 장애 변경 추적',error_log=LOG)
        self.assertEqual(agent.last_run['state'],'부분 완료')
        self.assertIn('충돌',answer)
        self.assertNotIn('장애 시각: 2026',answer)

    def test_past_deployment_description_is_not_a_deploy_command(self):
        agent, _ = self.agent('incident_trace')
        answer = agent.ask(f'배포하고 나서 장애가 났어. 배포 SHA {self.changed}의 변경 추적',error_log=LOG)
        self.assertEqual(agent.last_run['state'],'완료',answer)

    def test_invented_incident_boundary_cannot_start_tools(self):
        agent, _ = self.agent('incident_trace',incident_at='2026-12-14T12:00:00Z')
        agent.ask('장애 변경 추적',error_log=LOG)
        self.assertEqual(agent.last_run['state'],'확인 질문')
        self.assertEqual(agent.last_run['trace'],[])

    def test_impact_reads_real_callers_and_test_body_at_fixed_sha(self):
        agent, model = self.agent('change_impact', path='src/auth.py', query='authenticate')
        (self.root/'src/auth.py').write_text('UNCOMMITTED_CONTENT = True\n')
        answer = agent.ask('authenticate 영향 범위 조사')
        self.assertEqual(agent.last_run['state'], '완료', answer)
        final = json.dumps(model.requests[-1], ensure_ascii=False)
        self.assertIn('src/routes.py', final)
        self.assertIn('assert authenticate', final)
        self.assertNotIn('UNCOMMITTED_CONTENT', final)
        for row in agent.last_run['trace']:
            if row['action'] in ('files','read','references'):
                self.assertEqual(row['args']['ref'], self.later)

    def test_test_gaps_requires_diff_and_actual_assertion(self):
        agent, model = self.agent('test_gaps', refs={'local':self.changed,'github':''})
        answer = agent.ask('변경의 테스트 누락 조사')
        self.assertEqual(agent.last_run['state'], '완료', answer)
        final = json.dumps(model.requests[-1], ensure_ascii=False)
        self.assertIn('return 401', final)
        self.assertIn('assert authenticate', final)
        self.assertIn('== 200', final)
        self.assertTrue(any(row['action']=='commit' for row in agent.last_run['trace']))
        self.assertTrue(any(row['action']=='read' and row['args']['path']=='tests/test_auth.py' for row in agent.last_run['trace']))

    def test_unknown_target_and_symbol_are_not_invented(self):
        for path, query in [('src/missing.py',''), ('src/auth.py','does_not_exist')]:
            agent, model = self.agent('change_impact', path=path, query=query)
            agent.ask('영향 분석')
            self.assertNotEqual(agent.last_run['state'], '완료')
            self.assertEqual(len(model.requests), 1)

    def test_impact_without_target_asks_before_tools(self):
        agent, _ = self.agent('change_impact')
        self.assertIn('파일 경로', agent.ask('영향 분석'))
        self.assertEqual(agent.last_run['trace'], [])

    def test_missing_test_is_only_search_limit(self):
        (self.root/'tests/test_auth.py').unlink()
        sha = self.commit('remove tests', '2026-12-16T00:00:00Z')
        agent, _ = self.agent('change_impact', path='src/auth.py', refs={'local':sha,'github':''})
        answer = agent.ask('영향 분석')
        self.assertEqual(agent.last_run['state'], '완료', answer)
        self.assertIn('테스트 부재·미커버를 확정할 수 없습니다', answer)

    def test_reference_search_respects_paths_and_secret_gate(self):
        guard = ExportGuard({'local':{**POLICY,'allow_paths':['src/**']}})
        result = guard.inspect('local', LocalRepo(self.root), 'references', query='authenticate', ref=self.changed)
        self.assertTrue(any(row['path']=='src/routes.py' for row in result['matches']))
        self.assertFalse(any(row['path'].startswith('tests/') for row in result['matches']))
        with self.assertRaises(TransmissionBlocked):
            ExportGuard().inspect('local', LocalRepo(self.root), 'references', query='authenticate')
        (self.root/'src/credential.py').write_text('password="privatevalue123456"\n')
        with self.assertRaises(TransmissionBlocked):
            guard.inspect('local', LocalRepo(self.root), 'references', query='authenticate')


class RemoteChangeTests(unittest.TestCase):
    def test_pr_impact_checks_snapshot_and_reads_tests(self):
        selection = {**plan('change_impact',['github']), 'pr_number':42}
        model = Model(selection)
        store = AuditStore(':memory:')
        self.addCleanup(store.close)
        agent = ChatAgent(github='company/project',api_key='fake',transport=model,
                          policies={'github':POLICY},audit_store=store)
        backend = test_investigations.GitHubFixture()
        agent.sources['github'] = backend
        answer = agent.ask('PR #42 영향 분석')
        self.assertEqual(agent.last_run['state'], '완료', answer)
        self.assertTrue(any(row['action']=='pr_snapshot' for row in agent.last_run['trace']))
        backend.changed_pr = True
        backend.pr_reads = 0
        agent.ask('PR #42 영향 분석')
        self.assertNotEqual(agent.last_run['state'], '완료')


class ReferenceBoundaryTests(unittest.TestCase):
    def test_search_budget_is_reported_when_match_is_outside_scope(self):
        class Backend:
            reads = []
            def run(self, action, **kwargs):
                return [f'src/a{i:02}.py' for i in range(21)]
            def export_read(self, policy, path, ref):
                self.reads.append(path)
                return '1: needle()' if path.endswith('a20.py') else '1: unrelated()'
        backend = Backend()
        result = ExportGuard({'local':POLICY}).inspect('local',backend,'references',query='needle')
        self.assertEqual(len(backend.reads),20)
        self.assertEqual(result['matches'],[])
        self.assertTrue(result['truncated'])

    def test_explicit_sha_with_korean_suffix_is_not_treated_as_symbol(self):
        sha = 'a'*40
        runner = SimpleNamespace(record={'runbook':'test_gaps'},plan={'sources':['local'],'refs':{'local':''},'query':sha},
                                 question=f'커밋 {sha}의 테스트 누락 조사')
        change_analysis.normalize_target(runner)
        self.assertEqual(runner.plan['refs']['local'],sha)
        self.assertEqual(runner.plan['query'],'')

    def test_new_demos_use_same_required_steps(self):
        for question, book in [('2025-01-02T00:00:00Z 장애 변경 추적','incident_trace'),
                               ('src/login.py 영향 분석','change_impact'),('최근 커밋 테스트 누락','test_gaps')]:
            store = AuditStore(':memory:')
            try:
                agent = ChatAgent(demo=True,audit_store=store)
                answer = agent.ask(question)
                self.assertEqual(agent.last_run['runbook'],book,answer)
                self.assertEqual(agent.last_run['state'],'완료',answer)
            finally:
                store.close()


if __name__ == '__main__':
    unittest.main()
