import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from audit import AuditStore

from agent import ChatAgent, GitHubRepo, LocalRepo, safe_path, safe_ref


class RepositoryTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.git('init')
        self.git('config', 'user.email', 'test@example.com')
        self.git('config', 'user.name', 'Test')
        (self.root / 'login.py').write_text('def login():\n    return True\n', encoding='utf-8')
        (self.root / '.env').write_text('SECRET=hidden')
        (self.root / '.gitignore').write_text('.env\nignored.txt\n')
        self.git('add', 'login.py', '.gitignore')
        self.git('commit', '-m', 'add login')
        self.local = LocalRepo(self.root)

    def git(self, *args):
        return subprocess.run(['git', '-C', str(self.root), *args], capture_output=True, check=True)

    def tearDown(self):
        self.temp.cleanup()

    def test_commits_and_patch(self):
        self.assertIn('add login', self.local.run('commits'))
        self.assertIn('+def login()', self.local.run('commit'))

    def test_search_read_and_untracked(self):
        (self.root / 'new.py').write_text('hello new')
        (self.root / 'ignored.txt').write_text('secret')
        self.assertIn('login.py:1:', self.local.run('search', query='login'))
        self.assertIn('2:     return True', self.local.run('read', path='login.py'))
        self.assertIn('new.py', self.local.files())
        self.assertNotIn('ignored.txt', self.local.files())
        with self.assertRaises(ValueError):
            self.local.read('.env')
        with self.assertRaises(ValueError):
            self.local.read('../outside.txt')

    def test_worktree_and_staged_changes(self):
        (self.root / 'login.py').write_text('return False\n')
        self.git('add', 'login.py')
        self.assertIn('+return False', self.local.run('status'))

    def test_historical_read_and_search_use_the_requested_ref(self):
        (self.root / 'login.py').write_text('def changed():\n    return False\n')
        self.assertIn('return True', self.local.run('read', path='login.py', ref='HEAD'))
        self.assertIn('def login()', self.local.run('search', query='login', ref='HEAD'))
        self.assertNotIn('def login()', self.local.run('search', query='login'))

    def test_both_sources_connect(self):
        agent = ChatAgent(local=str(self.root), github='https://github.com/a/b', api_key='fake')
        self.assertEqual(set(agent.sources), {'local', 'github'})

    def test_empty_repository_can_read_files_and_status(self):
        empty = self.root / 'empty'
        empty.mkdir()
        subprocess.run(['git', '-C', str(empty), 'init'], capture_output=True, check=True)
        (empty / 'app.py').write_text('hello')
        repo = LocalRepo(empty)
        self.assertIn('아직 커밋이 없습니다', repo.run('status'))
        self.assertIn('hello', repo.run('read', path='app.py'))

    def test_no_write_operations(self):
        with self.assertRaises(ValueError):
            self.local.run('push')
        for value in ('--output=x', 'HEAD;whoami', '$(whoami)'):
            with self.assertRaises(ValueError):
                safe_ref(value)
        for path in ('/etc/passwd', '../secret', '.git/config', 'C:/secret', '.env.local'):
            with self.assertRaises(ValueError):
                safe_path(path)

    def test_runbook_fetches_diff_before_answer_and_keeps_followup(self):
        requests = []
        def model(url, token, data):
            requests.append(data)
            if 'response_format' in data:
                content = json.dumps({'decision': 'execute', 'reply': '', 'alternatives': [],
                    'runbook': 'recent_changes', 'sources': ['local'],
                    'refs': {'local': '', 'github': ''}, 'path': '', 'query': '',
                    'count': 1, 'reason': '최근 커밋 질문'})
            else:
                content = 'add login 커밋으로 로그인 함수를 추가했습니다.'
            return {'choices': [{'message': {'role': 'assistant', 'content': content}}]}
        agent = ChatAgent(local=str(self.root), api_key='fake', transport=model, policies={'local': {'mode':'selected','allow_paths':['**'],'allow_diffs':True}}, audit_store=AuditStore(':memory:'))
        self.assertIn('로그인', agent.ask('최근 커밋?'))
        self.assertEqual([e['action'] for e in agent.last_run['trace']], ['context', 'commits', 'commit'])
        self.assertIn('+def login()', requests[1]['messages'][-1]['content'])
        agent.ask('그 커밋은?')
        self.assertEqual(requests[2]['messages'][1]['content'], '최근 커밋?')
        self.assertEqual(agent.last_run['state'], '완료')

    def test_empty_history_not_committed_on_network_failure(self):
        def fail(*args):
            raise RuntimeError('network')
        agent = ChatAgent(local=str(self.root), api_key='fake', transport=fail, audit_store=AuditStore(':memory:'))
        with self.assertRaises(RuntimeError):
            agent.ask('질문')
        self.assertEqual(agent.history, [])


class GitHubTests(unittest.TestCase):
    def test_url_validation(self):
        self.assertEqual(GitHubRepo('https://github.com/a/b.git').repo, 'a/b')
        with self.assertRaises(ValueError):
            GitHubRepo('https://evil.com/a/b')

    def test_github_commit_and_file(self):
        repo = GitHubRepo('a/b')
        with patch('agent.api', return_value=[{'sha': 'abc', 'commit': {'message': 'fix', 'author': {'date': 'today'}}, 'html_url': 'https://github.com/a/b/commit/abc'}]):
            self.assertEqual(repo.run('commits')[0]['sha'], 'abc')
        with patch('agent.api', return_value={'encoding': 'base64', 'size': 6, 'content': 'aGVsbG8K', 'html_url': 'url'}):
            self.assertEqual(repo.run('read', path='app.py')['text'], '1: hello')

    def test_issues_exclude_prs(self):
        with patch('agent.api', return_value=[{'number': 1, 'title': 'PR', 'pull_request': {}}, {'number': 2, 'title': 'issue', 'state': 'open', 'html_url': 'url'}]):
            self.assertEqual(GitHubRepo('a/b').run('issues')[0]['number'], 2)

    def test_dual_source_and_no_key_validation(self):
        with self.assertRaises(ValueError):
            ChatAgent(github='a/b')
        agent = ChatAgent(github='a/b', api_key='fake')
        self.assertIn('github', agent.sources)
        self.assertIn('고정 예시', ChatAgent(demo=True, audit_store=AuditStore(':memory:')).ask('최근 커밋?'))


if __name__ == '__main__':
    unittest.main()
