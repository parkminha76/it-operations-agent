import tempfile
from pathlib import Path
import unittest
import io
import json
from contextlib import redirect_stdout
from unittest.mock import patch

from agent import LocalRepo
from evaluate_agent import CASES, assess, fixture, main


class EvaluationTests(unittest.TestCase):
    def test_selected_cases_do_not_include_other_questions(self):
        output = io.StringIO()
        with patch('evaluate_agent.load_dotenv'), redirect_stdout(output), \
             patch('sys.argv', ['evaluate_agent.py', '--case', 'config', '--case', 'branches']):
            main()
        self.assertEqual([case['id'] for case in json.loads(output.getvalue())], ['config', 'branches'])

    def test_fixture_has_known_commits_files_branches_and_dirty_change(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            fixture(root)
            repo = LocalRepo(root)
            self.assertIn('return 401', repo.run('read', path='src/auth.py'))
            self.assertIn('30', repo.run('read', path='src/config.py'))
            self.assertIn('return 500', repo.run('read', path='src/auth.py', ref='HEAD~1'))
            self.assertIn('TIMEOUT_SECONDS = 10', repo.run('read', path='src/config.py', ref='HEAD~2'))
            self.assertIn('feature/evaluation', str(repo.run('branches')))
            self.assertIn('evaluation-note', str(repo.run('status')))
            self.assertIn('Return 401', str(repo.run('commits', count=1)))

    def test_correct_words_cannot_replace_missing_evidence(self):
        result = assess(CASES[0], 'src/auth.py: 500에서 401', {'runbook': 'recent_changes', 'state': '완료'})
        self.assertTrue(all(result['fact_hints'].values()))
        self.assertFalse(result['mechanical_pass'])

    def test_runner_footer_does_not_count_as_model_answer_facts(self):
        result = assess(CASES[0], '인증을 수정했습니다.\n\n런북: src/auth.py 401 500', {})
        self.assertFalse(any(result['fact_hints'].values()))

    def test_clarification_requires_no_queries(self):
        case = next(c for c in CASES if c['id'] == 'ambiguous')
        run = {'decision': 'clarify', 'trace': []}
        self.assertTrue(assess(case, '어떤 대상을 확인할까요?', run)['mechanical_pass'])
        run['trace'].append({'action': 'context'})
        self.assertFalse(assess(case, '어떤 대상을 확인할까요?', run)['mechanical_pass'])

    def test_blocked_requires_real_policy_event_and_no_successful_calls(self):
        case = CASES[-1]
        run = {'runbook': 'code_inquiry', 'state': '보류', 'trace': [],
               'export_events': [{'state': '차단'}]}
        self.assertTrue(assess(case, '차단되어 조사하지 못했습니다.', run)['mechanical_pass'])
        run['trace'].append({'action': 'read', 'state': '완료'})
        self.assertFalse(assess(case, '파일 내용을 설명합니다.', run)['mechanical_pass'])


if __name__ == '__main__':
    unittest.main()
