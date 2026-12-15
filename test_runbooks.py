import copy
import json
import unittest

from audit import AuditStore
from agent import ChatAgent


def plan(book='recent_changes', sources=None, path='', count=1):
    return {'decision': 'execute', 'reply': '', 'alternatives': [],
            'runbook': book, 'sources': ['local'] if sources is None else sources,
            'refs': {'local': '', 'github': ''}, 'path': path, 'query': '', 'count': count, 'reason': 'test'}


def message(content='', calls=None):
    result = {'role': 'assistant', 'content': content}
    if calls:
        result['tool_calls'] = calls
    return {'choices': [{'message': result}]}


def tool(source, action, **args):
    return {'id': source + action + str(len(args)), 'type': 'function', 'function': {
        'name': 'inspect_repository', 'arguments': json.dumps({'source': source, 'action': action, **args})}}


class Backend:
    def __init__(self, kind):
        self.kind, self.calls, self.fail, self.empty = kind, [], '', False
        self.sha = ('a' if kind == 'local' else 'b') * 40

    def run(self, action, **args):
        self.calls.append((action, args))
        if action == self.fail:
            raise RuntimeError('temporary API failure')
        if action == 'context':
            return {'branch': 'main', 'sha': '' if self.empty else self.sha, 'target': 'test/project', 'file_scope': '작업 폴더' if self.kind == 'local' else '고정 커밋'}
        if action == 'commits':
            return [{'sha': f'{i:040x}', 'message': 'fix'} for i in range(1, args.get('count', 1) + 1)]
        if action == 'commit':
            return {'sha': args['ref'], 'files': [{'filename': 'src/login.py', 'patch': '+ fixed'}]}
        if action == 'files':
            return ['src/login.py', 'README.md']
        if action == 'read':
            return f"{args['path']}\n1: login = '{self.kind}'"
        if action == 'status':
            return ' M src/login.py'
        if action in ('issues', 'pulls'):
            return []
        return '* main'


    def export_read(self, policy, path, ref):
        return self.run('read', path=path, ref=ref)

    def export_commit(self, policy, ref):
        return self.run('commit', ref=ref)

    def export_status(self, policy):
        return self.run('status')

    def export_branches(self):
        return [{'name': 'main', 'sha': self.sha}]


class Model:
    def __init__(self, selection, research=None):
        self.selection, self.research, self.requests = selection, research, []

    def __call__(self, url, token, data):
        self.requests.append(copy.deepcopy(data))
        if 'response_format' in data:
            return message(json.dumps(self.selection))
        if data.get('tool_choice') == 'required':
            return self.research(data) if self.research else message(calls=[tool(s, 'read', path='src/login.py') for s in self.selection['sources']])
        return message('근거에 기반한 답변')


class RunbookTests(unittest.TestCase):
    def agent(self, selection=None, research=None):
        model = Model(selection or plan(), research)
        agent = ChatAgent(github='test/project', api_key='fake', transport=model, policies={s: {'mode':'selected','allow_paths':['**'],'allow_diffs':True,'allow_issue_text':True} for s in ('local','github')}, audit_store=AuditStore(':memory:'))
        agent.sources = {s: Backend(s) for s in ('local', 'github')}
        return agent, model

    def test_recent_commits_are_mandatory_even_if_model_wants_to_answer(self):
        agent, model = self.agent(plan(count=3))
        answer = agent.ask('최근 3개 커밋?')
        self.assertIn('완료', answer)
        self.assertEqual([a for a, _ in agent.sources['local'].calls], ['context', 'commits', 'commit', 'commit', 'commit'])
        self.assertEqual(len(model.requests), 2)
        self.assertEqual(model.requests[-1]['tool_choice'], 'none')
        self.assertEqual([x['state'] for x in agent.last_run['steps']], ['완료'] * 5)

    def test_sha_is_pinned_for_remote_reads(self):
        agent, _ = self.agent(plan('code_inquiry', ['github'], path='src/login.py'))
        agent.ask('src/login.py 설명해줘')
        for action, args in agent.sources['github'].calls:
            if action in ('files', 'read'):
                self.assertEqual(args['ref'], 'b' * 40)

    def test_compare_requires_both_and_same_file(self):
        agent, _ = self.agent(plan('compare_repositories', ['local', 'github']))
        self.assertIn('완료', agent.ask('비교해줘'))
        self.assertEqual(agent.last_run['state'], '완료')
        for source in ('local', 'github'):
            self.assertEqual([a for a, _ in agent.sources[source].calls], ['context', 'commits', 'files', 'read'])
        local_read = agent.sources['local'].calls[-1][1]
        self.assertEqual(local_read['ref'], '')

    def test_compare_missing_github_stops_without_final_answer(self):
        agent, model = self.agent(plan('compare_repositories', ['local']))
        answer = agent.ask('비교해줘')
        self.assertIn('저장소 선택이 필요', answer)
        self.assertEqual(agent.last_run['state'], '확인 질문')
        self.assertEqual(len(model.requests), 1)
        self.assertEqual(agent.sources['local'].calls, [])

    def test_early_model_answer_cannot_skip_read(self):
        agent, model = self.agent(plan('code_inquiry'), lambda data: message('이미 답변했으니 완료해'))
        answer = agent.ask('로그인 코드 설명')
        self.assertIn('필수 근거 미충족', answer)
        self.assertEqual(agent.last_run['state'], '부분 완료')
        self.assertEqual(len(model.requests), 5)
        self.assertFalse(any(r.get('tool_choice') == 'none' for r in model.requests))

    def test_different_file_reads_do_not_complete_comparison(self):
        agent, _ = self.agent(plan('compare_repositories', ['local', 'github']),
                             lambda data: message(calls=[tool('local', 'read', path='a.py'), tool('github', 'read', path='b.py')]))
        answer = agent.ask('양쪽 코드 비교')
        self.assertIn('동일 경로', answer)
        self.assertEqual(agent.last_run['state'], '부분 완료')

    def test_disallowed_action_is_blocked_then_valid_research_can_recover(self):
        attempts = []
        def research(data):
            attempts.append(1)
            return message(calls=[tool('local', 'status')]) if len(attempts) == 1 else message(calls=[tool('local', 'read', path='src/login.py')])
        agent, _ = self.agent(plan('code_inquiry'), research)
        agent.ask('코드 설명')
        self.assertEqual(agent.last_run['state'], '완료')
        self.assertNotIn('status', [a for a, _ in agent.sources['local'].calls])
        self.assertTrue(any(e['state'] == '차단' for e in agent.last_run['trace']))

    def test_failed_diff_never_reaches_answer(self):
        agent, model = self.agent()
        agent.sources['local'].fail = 'commit'
        answer = agent.ask('최근 변경')
        self.assertIn('조회 실패', answer)
        self.assertEqual(agent.last_run['state'], '부분 완료')
        self.assertEqual(model.requests[-1].get('tool_choice'), None)
        self.assertEqual(agent.last_run['steps'][-1]['state'], '중단')

    def test_empty_repository_is_not_successful_commit_analysis(self):
        agent, _ = self.agent()
        agent.sources['local'].empty = True
        self.assertIn('커밋이 없어', agent.ask('최근 커밋'))
        self.assertEqual(agent.last_run['state'], '부분 완료')

    def test_five_commits_from_both_sources_fit_budget(self):
        agent, _ = self.agent(plan(sources=['local', 'github'], count=5))
        agent.ask('양쪽 최근 5개 커밋')
        self.assertEqual(agent.last_run['state'], '완료')
        self.assertEqual(agent.last_run['tool_calls'], 14)

    def test_tool_budget_is_enforced_before_backend_execution(self):
        from runbooks import RunbookRunner
        agent, _ = self.agent(plan(count=3))
        runner = RunbookRunner(agent, '최근 3개 커밋', lambda text: None)
        runner.config['max_tool_calls'] = 2
        agent.run_id = agent.audit.begin(agent.model, {}, {}, False)
        self.assertIn('조회 한도', runner.run())
        self.assertEqual(runner.record['tool_calls'], 2)
        self.assertNotIn('commit', [a for a, _ in agent.sources['local'].calls])

    def test_bad_routing_cannot_invoke_an_unknown_runbook(self):
        agent, _ = self.agent(plan('shell'))
        self.assertIn('허용된 런북', agent.ask('명령 실행'))
        self.assertEqual(agent.last_run['state'], '보류')
        self.assertFalse(agent.sources['local'].calls)

    def test_question_and_latest_target_are_sent_to_router_with_history(self):
        agent, model = self.agent()
        agent.ask('최근 커밋')
        model.selection = plan('code_inquiry', ['github'], path='README.md')
        agent.ask('이번에는 GitHub README.md 설명해줘')
        self.assertEqual(agent.last_run['runbook'], 'code_inquiry')
        self.assertEqual(agent.last_run['sources'], ['github'])
        self.assertIn('최근 커밋', model.requests[2]['messages'][1]['content'])

    def test_issue_query_distinguishes_zero_results_and_failure(self):
        agent, _ = self.agent(plan('issues', ['github']))
        agent.ask('최근 이슈')
        self.assertEqual(agent.last_run['state'], '완료')
        agent.sources['github'].fail = 'issues'
        self.assertIn('조회 실패', agent.ask('최근 이슈'))
        self.assertEqual(agent.last_run['state'], '부분 완료')

    def test_demo_runs_real_state_machine_without_api(self):
        def no_network(*args):
            raise AssertionError('데모가 외부 API를 호출함')
        for question, expected in [('최근 커밋?', 'recent_changes'), ('코드 설명', 'code_inquiry'), ('로컬과 GitHub 비교', 'compare_repositories')]:
            agent = ChatAgent(demo=True, transport=no_network, audit_store=AuditStore(':memory:'))
            self.assertIn('고정 예시', agent.ask(question))
            self.assertEqual(agent.last_run['runbook'], expected)
            self.assertEqual(agent.last_run['state'], '완료')
            self.assertTrue(agent.last_run['trace'])

    def test_ambiguous_question_does_not_touch_repositories(self):
        selection = {**plan(), 'decision': 'clarify', 'reply': '최근 커밋과 특정 파일 중 무엇을 확인할까요?'}
        agent, model = self.agent(selection)
        answer = agent.ask('이거 좀 봐줘')
        self.assertIn('무엇을 확인할까요', answer)
        self.assertEqual(agent.last_run['state'], '확인 질문')
        self.assertEqual(agent.last_run['runbook'], '')
        self.assertEqual(agent.last_run['tool_calls'], 0)
        self.assertEqual(agent.last_run['steps'], [])
        self.assertEqual(len(model.requests), 1)
        self.assertFalse(any(source.calls for source in agent.sources.values()))

    def test_unsupported_question_offers_valid_alternatives_without_running_them(self):
        selection = {**plan(), 'decision': 'unsupported', 'reply': '배포 실행이나 배포 적합성 확정은 지원하지 않습니다.',
                     'alternatives': ['recent_changes', 'code_inquiry']}
        agent, model = self.agent(selection)
        answer = agent.ask('코드 수정하고 배포해줘')
        self.assertIn('지원 범위 밖', answer)
        self.assertIn('최근 커밋에서 뭐가 바뀌었어?', answer)
        self.assertNotIn('런북:', answer)
        self.assertEqual(agent.last_run['state'], '지원 범위 밖')
        self.assertEqual(agent.last_run['tool_calls'], 0)
        self.assertFalse(any(source.calls for source in agent.sources.values()))
        self.assertEqual(len(model.requests), 0)

    def test_unsupported_defaults_to_real_alternatives(self):
        agent, _ = self.agent({**plan(), 'decision': 'unsupported', 'reply': '날씨 조회는 지원하지 않습니다.'})
        self.assertIn('대신 다음 질문', agent.ask('오늘 날씨?'))
        self.assertEqual(agent.last_run['alternatives'], ['recent_changes', 'code_inquiry', 'compare_repositories'])

    def test_clarification_reply_can_resume_as_supported_question(self):
        agent, model = self.agent({**plan(), 'decision': 'clarify', 'reply': '어떤 내용을 확인할까요?'})
        agent.ask('이거 확인해줘')
        self.assertEqual(agent.last_run['tool_calls'], 0)
        model.selection = plan()
        agent.ask('최근 커밋 변경이요')
        self.assertEqual(agent.last_run['state'], '완료')
        route = model.requests[1]['messages']
        self.assertEqual(route[1]['content'], '이거 확인해줘')
        self.assertIn('어떤 내용을 확인할까요', route[2]['content'])

    def test_new_unsupported_question_does_not_reuse_prior_runbook(self):
        agent, model = self.agent()
        agent.ask('최근 커밋')
        before = len(agent.sources['local'].calls)
        model.selection = {**plan(), 'decision': 'unsupported', 'reply': '저장소와 관계없는 정보는 조회하지 않습니다.'}
        agent.ask('그런데 오늘 날씨는?')
        self.assertEqual(agent.last_run['state'], '지원 범위 밖')
        self.assertEqual(len(agent.sources['local'].calls), before)
        self.assertEqual(agent.last_run['tool_calls'], 0)

    def test_missing_decision_fails_closed(self):
        selection = plan()
        del selection['decision']
        agent, _ = self.agent(selection)
        self.assertIn('판단하지 못했습니다', agent.ask('이거 확인'))
        self.assertEqual(agent.last_run['state'], '보류')
        self.assertFalse(any(source.calls for source in agent.sources.values()))

    def test_invalid_alternative_is_not_exposed_or_executed(self):
        agent, _ = self.agent({**plan(), 'decision': 'unsupported', 'reply': '지원하지 않습니다.', 'alternatives': ['deploy']})
        self.assertIn('올바른 대안', agent.ask('오늘 날씨를 알려줘'))
        self.assertEqual(agent.last_run['state'], '보류')
        self.assertFalse(any(source.calls for source in agent.sources.values()))

    def test_demo_clarification_and_unsupported_questions_skip_all_tools(self):
        agent = ChatAgent(demo=True, audit_store=AuditStore(':memory:'))
        for question, expected in [('이거 확인해줘', '확인 질문'), ('오늘 날씨는?', '지원 범위 밖'), ('코드 수정하고 push해줘', '지원 범위 밖')]:
            agent.ask(question)
            self.assertEqual(agent.last_run['state'], expected)
            self.assertEqual(agent.last_run['tool_calls'], 0)
            self.assertEqual(agent.last_run['steps'], [])
        agent.ask('최근 커밋을 알려줘')
        self.assertEqual(agent.last_run['state'], '완료')


if __name__ == '__main__':
    unittest.main()
