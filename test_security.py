"""Exercise real Git exports and verify the actual model payload / persisted bytes."""
import copy
import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from agent import ChatAgent, LocalRepo, GitHubRepo
from audit import AuditStore, AuditError, repository_id
from security import ExportGuard, TransmissionPolicy, TransmissionBlocked
from test_runbooks import plan, message

ALLOW = {'mode': 'selected', 'allow_paths': ['src/app.py', 'README.md'], 'allow_diffs': True}


class ExportTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.temp = tempfile.TemporaryDirectory()
        cls.root = Path(cls.temp.name)
        cls.git('init')
        cls.git('config', 'user.name', 'Test')
        cls.git('config', 'user.email', 'test@example.com')
        (cls.root / 'src').mkdir()
        (cls.root / 'private').mkdir()
        (cls.root / 'src/app.py').write_text('PUBLIC_CODE_SENTINEL = True\n')
        (cls.root / 'private/secret.txt').write_text('RESTRICTED_CONTENT_SENTINEL\n')
        (cls.root / 'README.md').write_text('Public readme\n')
        cls.git('add', '.')
        cls.git('commit', '-m', 'RESTRICTED_COMMIT_MESSAGE_SENTINEL')
        cls.first = cls.git('rev-parse', 'HEAD').strip()
        cls.git('mv', 'private/secret.txt', 'src/renamed.py')
        cls.git('commit', '-m', 'rename private file')
        cls.rename = cls.git('rev-parse', 'HEAD').strip()
        cls.repo = LocalRepo(cls.root)

    @classmethod
    def git(cls, *args):
        result = subprocess.run(['git', '-C', str(cls.root), *args], capture_output=True, encoding='utf-8')
        if result.returncode:
            raise RuntimeError('Test Git failed: ' + result.stderr.strip())
        return result.stdout

    @classmethod
    def tearDownClass(cls):
        cls.temp.cleanup()

    def test_default_metadata_does_not_export_code_or_commit_messages(self):
        guard = ExportGuard()
        data = guard.inspect('local', self.repo, 'commits', ref=self.first)
        self.assertNotIn('RESTRICTED_COMMIT', json.dumps(data))
        with self.assertRaises(TransmissionBlocked):
            guard.inspect('local', self.repo, 'read', path='src/app.py', ref=self.first)
        with self.assertRaises(TransmissionBlocked):
            guard.inspect('local', self.repo, 'commit', ref=self.first)

    def test_allow_and_exclude_rules_and_sensitive_file_overrides(self):
        policy = TransmissionPolicy({'mode':'selected','allow_paths':['**'],'exclude_paths':['private/**']})
        self.assertTrue(policy.permits('src/app.py'))
        for path in ('private/secret.txt', '.env.local', 'src/.env', '.aws/config', 'data/audit.sqlite3', '.git/config', '../outside', 'x.pem', '.netrc', 'credentials.json', '.streamlit/secrets.toml'):
            self.assertFalse(policy.permits(path), path)
        with self.assertRaises(ValueError):
            TransmissionPolicy({'mode': 'selected'})

    def test_scoped_diff_excludes_restricted_root_commit_file(self):
        guard = ExportGuard({'local': ALLOW})
        data = guard.inspect('local', self.repo, 'commit', ref=self.first)
        raw = json.dumps(data)
        self.assertIn('PUBLIC_CODE_SENTINEL', raw)
        self.assertNotIn('RESTRICTED_CONTENT_SENTINEL', raw)
        self.assertNotIn('private/secret.txt', raw)
        self.assertNotIn('RESTRICTED_COMMIT_MESSAGE', raw)

    def test_rename_requires_old_and_new_paths_to_be_allowed(self):
        guard = ExportGuard({'local': {'mode':'selected','allow_paths':['src/**'],'allow_diffs':True}})
        with self.assertRaises(TransmissionBlocked):
            guard.inspect('local', self.repo, 'commit', ref=self.rename)

    def test_search_only_reads_and_returns_allowed_paths(self):
        guard = ExportGuard({'local': ALLOW})
        data = guard.inspect('local', self.repo, 'search', query='SENTINEL', ref=self.first)
        self.assertIn('PUBLIC_CODE_SENTINEL', json.dumps(data))
        self.assertNotIn('RESTRICTED_CONTENT_SENTINEL', json.dumps(data))

    def test_worktree_diff_is_filtered(self):
        (self.root / 'src/app.py').write_text('PUBLIC_CODE_SENTINEL = False\n')
        (self.root / 'private/new.txt').write_text('RESTRICTED_WORKTREE_SENTINEL\n')
        guard = ExportGuard({'local': ALLOW})
        raw = json.dumps(guard.inspect('local', self.repo, 'status'))
        self.assertIn('PUBLIC_CODE_SENTINEL', raw)
        self.assertNotIn('RESTRICTED_WORKTREE_SENTINEL', raw)
        self.assertNotIn('private/new.txt', raw)

    def test_known_secret_blocks_read_before_it_reaches_model(self):
        (self.root / 'src/token.py').write_text("api_key = 'sk-proj-012345678901234567890123456789'\n")
        guard = ExportGuard({'local': {'mode':'selected','allow_paths':['src/token.py']}})
        with self.assertRaises(TransmissionBlocked):
            guard.inspect('local', self.repo, 'read', path='src/token.py')

    def test_quoted_password_cannot_hide_behind_json_escaping(self):
        (self.root / 'src/password.py').write_text('password = "superprivate123456"\n')
        guard = ExportGuard({'local': {'mode':'selected','allow_paths':['src/password.py']}})
        with self.assertRaises(TransmissionBlocked):
            guard.inspect('local', self.repo, 'read', path='src/password.py')

    def test_local_alias_to_excluded_file_is_denied(self):
        alias = self.root / 'src/alias.py'
        try:
            alias.symlink_to(self.root / 'src/renamed.py')
        except OSError:
            self.skipTest('이 Windows 계정에서 심볼릭 링크 생성 권한 없음')
        guard = ExportGuard({'local': {'mode':'selected','allow_paths':['src/alias.py']}})
        with self.assertRaises(TransmissionBlocked):
            guard.inspect('local', self.repo, 'read', path='src/alias.py')

    def test_actual_model_payload_only_contains_allowed_code(self):
        sent = []
        selection = plan('code_inquiry', path='src/app.py')
        def model(url, token, payload):
            sent.append(copy.deepcopy(payload))
            return message(json.dumps(selection)) if 'response_format' in payload else message('ANSWER_CONTENT_SENTINEL')
        store = AuditStore(':memory:')
        self.addCleanup(store.close)
        agent = ChatAgent(local=str(self.root), api_key='not-a-real-key', transport=model,
                          policies={'local': ALLOW}, audit_store=store)
        agent.ask('USER_QUESTION_SENTINEL src/app.py 설명')
        raw = json.dumps(sent)
        self.assertIn('PUBLIC_CODE_SENTINEL', raw)
        self.assertNotIn('RESTRICTED_CONTENT_SENTINEL', raw)
        self.assertNotIn(str(self.root), raw)
        logged = json.dumps(store.read_run(agent.run_id))
        for secret in ('PUBLIC_CODE_SENTINEL', 'USER_QUESTION_SENTINEL', 'ANSWER_CONTENT_SENTINEL', 'not-a-real-key'):
            self.assertNotIn(secret, logged)
        self.assertEqual(store.get(agent.run_id)['state'], '완료')

    def test_secret_in_question_blocks_first_external_call_and_is_not_logged(self):
        calls = []
        store = AuditStore(':memory:')
        self.addCleanup(store.close)
        agent = ChatAgent(local=str(self.root), api_key='not-a-real-key', audit_store=store, transport=lambda *args: calls.append(args))
        secret = 'sk-proj-012345678901234567890123456789'
        with self.assertRaises(TransmissionBlocked):
            agent.ask('이 값 확인: ' + secret)
        self.assertEqual(calls, [])
        self.assertNotIn(secret, json.dumps(store.read_run(agent.run_id)))
        self.assertEqual(store.get(agent.run_id)['state'], '실패')

    def test_audit_failure_prevents_model_request(self):
        calls = []
        store = AuditStore(':memory:')
        self.addCleanup(store.close)
        agent = ChatAgent(local=str(self.root), api_key='fake', audit_store=store, transport=lambda *args: calls.append(args))
        with patch.object(store, 'event', side_effect=AuditError('disk full')):
            with self.assertRaises(AuditError):
                agent.ask('최근 커밋')
        self.assertEqual(calls, [])

    def test_policy_revocation_clears_old_model_context(self):
        sent = []
        selection = plan('code_inquiry', path='src/app.py')
        def model(url, token, payload):
            sent.append(copy.deepcopy(payload))
            return message(json.dumps(selection)) if 'response_format' in payload else message('OLD_PRIVATE_ANSWER_SENTINEL')
        store = AuditStore(':memory:')
        self.addCleanup(store.close)
        agent = ChatAgent(local=str(self.root), api_key='fake', policies={'local': ALLOW}, audit_store=store, transport=model)
        agent.ask('src/app.py 설명')
        agent.guard.policies['local'] = TransmissionPolicy()
        result = agent.ask('다시 설명')
        self.assertEqual(agent.last_run['state'], '부분 완료')
        self.assertIn('전송 허용 범위', result)
        self.assertNotIn('OLD_PRIVATE_ANSWER_SENTINEL', json.dumps(sent[2:]))


class GitHubExportTests(unittest.TestCase):
    def test_remote_rename_and_unknown_fields_do_not_leak(self):
        repo = GitHubRepo('a/b')
        guard = ExportGuard({'github': {'mode':'selected','allow_paths':['src/**'],'allow_diffs':True}})
        data = {'sha':'a'*40,'message':'PRIVATE_MESSAGE','files':[
            {'filename':'src/a.py','patch':'+ public','unexpected':'PRIVATE_EXTRA'},
            {'filename':'src/alias.py','previous_filename':'private/key.txt','patch':'+ PRIVATE_PATCH'}]}
        with patch.object(repo, 'get', return_value=data):
            raw = json.dumps(guard.inspect('github', repo, 'commit', ref='a'*40))
        self.assertIn('public', raw)
        self.assertNotIn('PRIVATE_', raw)

    def test_remote_symlink_does_not_follow_contents_endpoint(self):
        repo = GitHubRepo('a/b')
        guard = ExportGuard({'github': {'mode':'selected','allow_paths':['src/**']}})
        with patch.object(repo, 'get', return_value={'tree':[{'path':'src/alias.py','type':'blob','mode':'120000','sha':'b'*40}]}) as api:
            with self.assertRaises(TransmissionBlocked):
                guard.inspect('github', repo, 'read', path='src/alias.py', ref='a'*40)
            self.assertEqual(api.call_count, 1)

    def test_issue_body_needs_separate_explicit_permission(self):
        repo = GitHubRepo('a/b')
        with patch.object(repo, 'run', return_value=[{'number':1,'state':'open','title':'PRIVATE_TITLE','body':'PRIVATE_BODY','url':'https://github.com/a/b/issues/1'}]):
            raw = json.dumps(ExportGuard().inspect('github', repo, 'issues'))
        self.assertNotIn('PRIVATE_', raw)


class AuditTests(unittest.TestCase):
    def test_records_and_policy_survive_restart_and_new_chat(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / 'audit.sqlite3'
            store = AuditStore(path)
            key = repository_id('github', 'a/b')
            store.save_policy(key, ALLOW)
            agent = ChatAgent(demo=True, audit_store=store)
            agent.ask('최근 커밋')
            run_id = agent.run_id
            agent.ask('오늘 날씨?')
            store.close()
            restored = AuditStore(path)
            try:
                self.assertEqual(restored.get(run_id)['state'], '완료')
                self.assertIsNotNone(restored.get(run_id)['ended'])
                self.assertEqual(len(restored.list_runs()), 2)
                self.assertEqual(restored.policy(key)['allow_paths'], ALLOW['allow_paths'])
            finally:
                restored.close()

    def test_unfinished_run_is_retained_without_replay(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / 'audit.sqlite3'
            store = AuditStore(path)
            run_id = store.begin('model', {}, {}, False)
            store.close()
            restored = AuditStore(path)
            try:
                self.assertIsNone(restored.get(run_id)['ended'])
            finally:
                restored.close()


if __name__ == '__main__':
    unittest.main()
