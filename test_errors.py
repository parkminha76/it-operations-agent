import io
import json
import socket
import ssl
import unittest
import urllib.error
from unittest.mock import patch

from agent import api
from errors import ServiceError, service_error
import test_runbooks


class DiagnosticTests(unittest.TestCase):
    def http_error(self, status, headers=None):
        return urllib.error.HTTPError('https://user:private@example.invalid/?token=hidden', status,
                                      'private-token', headers or {}, io.BytesIO(b'private response'))

    def test_http_categories_and_no_remote_secrets(self):
        cases = [(401, {}, 'authentication'), (403, {}, 'permission'),
                 (403, {'X-RateLimit-Remaining': '0'}, 'rate_limit'),
                 (403, {'Retry-After': '30'}, 'rate_limit'), (404, {}, 'not_found_or_private'),
                 (429, {}, 'rate_limit'), (500, {}, 'service_unavailable'),
                 (422, {}, 'invalid_request'), (410, {}, 'gone'), (409, {}, 'http_error')]
        for status, headers, code in cases:
            with self.subTest(status=status, headers=headers):
                error = service_error(self.http_error(status, headers), 'GitHub', True)
                self.assertEqual(error.code, code)
                self.assertIn(f'HTTP {status}', str(error))
                self.assertNotIn('private', str(error).replace('not_found_or_private', ''))
                self.assertNotIn('example.invalid', str(error))
                self.assertNotIn('hidden', str(error))

    def test_404_is_honest_about_private_repository_ambiguity(self):
        error = service_error(self.http_error(404), 'GitHub', False)
        self.assertIn('단정할 수 없습니다', str(error))
        self.assertIn('토큰을 설정', str(error))
        self.assertEqual(service_error(self.http_error(404), 'OpenAI', True).code, 'not_found')

    def test_network_categories_do_not_reveal_raw_reason(self):
        for reason, code in [(socket.gaierror('private'), 'dns'), (TimeoutError('private'), 'timeout'),
                             (ssl.SSLError('private'), 'tls'), (ConnectionRefusedError('private'), 'connection_refused'),
                             (OSError('private'), 'network')]:
            error = service_error(urllib.error.URLError(reason), 'GitHub')
            self.assertEqual(error.code, code)
            self.assertNotIn('private', str(error))

    def test_permission_and_log_errors_have_service_specific_guidance(self):
        error = service_error(self.http_error(403), 'OpenAI', True)
        self.assertIn('모델 사용 권한', str(error))
        self.assertNotIn('SSO', str(error))
        for status, phrase in [(403, '서명 주소 만료'), (404, '로그 보관 기간')]:
            error = service_error(self.http_error(status), 'GitHub 로그 저장소')
            self.assertIn(phrase, str(error))
            self.assertNotIn('모델', str(error))

    def test_real_api_wrapper_classifies_http_and_closes_body(self):
        original = self.http_error(401)
        with patch('agent.urllib.request.urlopen', side_effect=original):
            with self.assertRaises(ServiceError) as caught:
                api('https://api.github.com/repos/a/b', 'private-token')
        self.assertEqual(caught.exception.code, 'authentication')
        self.assertTrue(original.fp.closed)
        self.assertNotIn('private-token', str(caught.exception))

    def test_api_wrapper_classifies_invalid_json(self):
        response = io.BytesIO(b'not JSON private contents')
        with patch('agent.urllib.request.urlopen', return_value=response):
            with self.assertRaises(ServiceError) as caught:
                api('https://api.openai.com/v1/chat/completions')
        self.assertEqual(caught.exception.code, 'invalid_response')
        self.assertNotIn('private', str(caught.exception))

    def test_repository_error_survives_runbook_and_audit(self):
        agent, model = test_runbooks.RunbookTests().agent()
        error = service_error(self.http_error(403), 'GitHub', True)
        with patch.object(agent.sources['local'], 'run', side_effect=error):
            answer = agent.ask('최근 커밋?')
        self.assertIn('[permission]', answer)
        self.assertIn('조직 승인', answer)
        self.assertEqual(agent.last_run['error_code'], 'permission')
        self.assertEqual(agent.last_run['trace'][0]['state'], '실패')
        self.assertEqual(len(model.requests), 1)
        self.assertEqual(agent.audit.read_run(agent.run_id)['detail']['error_code'], 'permission')
        agent.audit.close()

    def test_model_error_preserves_code(self):
        agent, _ = test_runbooks.RunbookTests().agent()
        agent.transport = lambda *args: (_ for _ in ()).throw(service_error(self.http_error(401), 'OpenAI'))
        with self.assertRaises(ServiceError):
            agent.ask('최근 커밋?')
        self.assertEqual(agent.last_run['error_code'], 'authentication')
        agent.audit.close()


if __name__ == '__main__':
    unittest.main()
