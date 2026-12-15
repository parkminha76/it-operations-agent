import unittest
import json

from security import check_text, TransmissionBlocked, redact
from test_runbooks import Model, plan
from agent import ChatAgent
from audit import AuditStore
from test_runbooks import Backend, message


class AnswerQualityTests(unittest.TestCase):
    def test_missing_github_clarification_names_connection_and_number(self):
        model = Model({**plan(), 'decision': 'clarify', 'reply': '번호는요?'})
        store = AuditStore(':memory:')
        self.addCleanup(store.close)
        agent = ChatAgent(github='test/project', api_key='fake', transport=model, audit_store=store)
        agent.sources = {'local': object()}
        answer = agent.ask('PR 검토해줘')
        self.assertIn('GitHub 저장소를 추가', answer)
        self.assertIn('PR 번호', answer)
        self.assertEqual(agent.last_run['tool_calls'], 0)

    def test_false_unsupported_is_reviewed_once_before_execution(self):
        model = Model(plan(count=2))
        requests = []
        def transport(url, token, data):
            requests.append(data)
            if len(requests) == 1:
                return message(json.dumps({**plan(), 'decision': 'unsupported', 'runbook': '',
                                           'reply': '여러 커밋은 지원하지 않습니다.'}))
            return model(url, token, data)
        store = AuditStore(':memory:')
        self.addCleanup(store.close)
        agent = ChatAgent(github='test/project', api_key='fake', transport=transport, audit_store=store,
                          policies={'local': {'mode': 'selected', 'allow_paths': ['**'], 'allow_diffs': True}})
        agent.sources = {'local': Backend('local')}
        agent.ask('최근 2개 커밋?')
        self.assertEqual(agent.last_run['state'], '완료')
        self.assertEqual(len(requests), 3)
        self.assertEqual(sum(action == 'commit' for action, _ in agent.sources['local'].calls), 2)

    def test_variable_references_and_calls_are_not_password_literals(self):
        for text in ('username, password = get_auth_from_url(proxy)', 'password=password,',
                     'password = get_password()', 'password = get_auth_from_url (proxy)'):
            with self.subTest(text=text):
                check_text(text)
                self.assertEqual(redact(text), text)

    def test_literal_and_known_secrets_still_block(self):
        for text in ('password="superprivate123456"', 'password=superprivate123456',
                     'password="password"', 'password="get_auth_from_url(proxy)"',
                     'password=sk-proj-012345678901234567890123456789()',
                     'password=AKIA0123456789012345()',
                     'https://username:password@example.invalid'):
            with self.subTest(text=text):
                with self.assertRaises(TransmissionBlocked):
                    check_text(text)
        with self.assertRaises(TransmissionBlocked):
            check_text('password = get_password()', ('get_password',))

    def test_local_only_alternatives_exclude_github_and_comparison(self):
        selection = plan(sources=['local'])
        selection.update(decision='unsupported', runbook='', reply='배포 실행은 지원하지 않습니다.',
                         alternatives=['pr_review', 'compare_repositories', 'code_inquiry'])
        model = Model(selection)
        store = AuditStore(':memory:')
        self.addCleanup(store.close)
        agent = ChatAgent(github='test/project', api_key='fake', transport=model, audit_store=store)
        agent.sources = {'local': object()}
        answer = agent.ask('별자리 운세를 알려줘')
        self.assertEqual(agent.last_run['alternatives'], ['code_inquiry'])
        self.assertNotIn('PR #42', answer)
        self.assertEqual(agent.last_run['trace'], [])

    def test_explicit_deploy_request_never_reaches_model_or_tools(self):
        model = Model(plan())
        store = AuditStore(':memory:')
        self.addCleanup(store.close)
        agent = ChatAgent(github='test/project', api_key='fake', transport=model, audit_store=store)
        answer = agent.ask('운영 서버에 배포하고 서비스를 재시작해줘')
        self.assertIn('지원 범위 밖', answer)
        self.assertEqual(model.requests, [])
        self.assertEqual(agent.last_run['tool_calls'], 0)


if __name__ == '__main__':
    unittest.main()
