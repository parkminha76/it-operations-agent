import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

import evaluate_github


class GitHubEvaluationTests(unittest.TestCase):
    def test_private_repository_is_rejected_before_agent_creation(self):
        with patch('evaluate_github.load_dotenv'), patch('evaluate_github.os.getenv', side_effect=lambda name, default='': 'example' if name == 'OPENAI_API_KEY' else default), \
             patch('sys.argv', ['evaluate_github.py', '--repo', 'a/b', '--pr', '1']), \
             patch('evaluate_github.GitHubRepo') as repo, patch('evaluate_github.ChatAgent') as agent:
            repo.return_value.get.return_value = {'private': True}
            with self.assertRaises(SystemExit):
                evaluate_github.main()
            agent.assert_not_called()

    def test_pr_only_report_checks_steps_and_copies_evidence(self):
        class Agent:
            run_id = None
            last_run = {}
            def __init__(self, **kwargs):
                self.policy = kwargs['policies']['github']
            def inspect(self, source, backend, action, **kwargs):
                return {'branch': 'original'}
            def ask(self, question, progress):
                self.last_run = {'runbook': 'pr_review', 'state': '완료'}
                for action in ('pr_details', 'pr_files', 'pr_discussion', 'read', 'pr_snapshot'):
                    value = self.inspect('github', None, action)
                    value['branch'] = 'mutated'
                return 'synthetic harness response'
        with tempfile.TemporaryDirectory() as folder:
            output = Path(folder) / 'report.json'
            with patch('evaluate_github.load_dotenv'), \
                 patch('evaluate_github.os.getenv', side_effect=lambda name, default='': 'example' if name == 'OPENAI_API_KEY' else default), \
                 patch('sys.argv', ['evaluate_github.py', '--repo', 'a/b', '--pr', '1', '--output', str(output)]), \
                 patch('evaluate_github.GitHubRepo', return_value=Mock(repo='a/b', get=lambda: {'private': False})), \
                 patch('evaluate_github.ChatAgent', Agent):
                evaluate_github.main()
            report = json.loads(output.read_text(encoding='utf-8'))
            self.assertEqual(len(report['results']), 1)
            self.assertTrue(report['results'][0]['mechanical_pass'])
            self.assertIn('미평가', report['results'][0]['semantic_verdict'])
            self.assertEqual(report['results'][0]['evidence'][0]['result']['branch'], 'original')


if __name__ == '__main__':
    unittest.main()
