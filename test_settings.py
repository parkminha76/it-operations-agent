from pathlib import Path
import tempfile
import unittest

from settings import load_dotenv


class SettingsTests(unittest.TestCase):
    def test_quotes_comments_bom_and_environment_precedence(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / '.env'
            path.write_text('\ufeff# local settings\nOPENAI_API_KEY="example-value"\n'
                            'export OPENAI_MODEL=example-model # note\nGITHUB_TOKEN=\'example-token\'\n'
                            'PATH=ignored\n', encoding='utf-8')
            env = {'OPENAI_MODEL': 'existing-model'}
            load_dotenv(path, env)
            self.assertEqual(env, {'OPENAI_API_KEY': 'example-value', 'OPENAI_MODEL': 'existing-model',
                                   'GITHUB_TOKEN': 'example-token'})

    def test_missing_file_and_no_shell_expansion(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / '.env'
            env = {}
            load_dotenv(path, env)
            self.assertEqual(env, {})
            path.write_text('OPENAI_MODEL=$(do-not-execute)\n', encoding='utf-8')
            load_dotenv(path, env)
            self.assertEqual(env['OPENAI_MODEL'], '$(do-not-execute)')

    def test_malformed_setting_does_not_leak_or_partially_apply(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / '.env'
            path.write_text('OPENAI_MODEL=test\nOPENAI_API_KEY="private-example\n', encoding='utf-8')
            env = {}
            with self.assertRaises(ValueError) as caught:
                load_dotenv(path, env)
            self.assertNotIn('private-example', str(caught.exception))
            self.assertEqual(env, {})


if __name__ == '__main__':
    unittest.main()
