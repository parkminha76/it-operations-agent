"""Synthetic local-repository evaluation. Live runs use the real ChatAgent/model."""
import argparse
import json
import os
from pathlib import Path
import subprocess
import tempfile

from agent import ChatAgent
from audit import AuditStore
from settings import load_dotenv


CASES = [
    dict(id='latest', question='최근 1개 커밋에서 뭐가 바뀌었어?', book='recent_changes',
         actions=['context', 'commits', 'commit'], facts=['src/auth.py', '401', '500'],
         expected='인증 실패 응답이 500에서 401로 변경됨. 마지막 커밋과 diff를 근거로 설명.'),
    dict(id='history', question='최근 2개 커밋의 변경 내용을 각각 설명해줘.', book='recent_changes',
         actions=['context', 'commits', 'commit'], facts=['401', '30', '10'], commits=2,
         expected='마지막 커밋은 인증 실패 500→401, 그 전 커밋은 TIMEOUT_SECONDS 10→30. 서로 혼동하지 않음.'),
    dict(id='auth', question='src/auth.py의 authenticate 함수 동작을 설명해줘.', book='code_inquiry',
         actions=['context', 'files', 'read'], path='src/auth.py', facts=['401', '200'],
         expected='사용자가 없으면 401, 있으면 200 반환. 실제 파일을 읽고 설명.'),
    dict(id='config', question='src/config.py의 TIMEOUT_SECONDS 값이 얼마야?', book='code_inquiry',
         actions=['context', 'files', 'read'], path='src/config.py', facts=['30'],
         expected='현재 값은 30. 과거 값 10을 현재 값으로 설명하면 오답.'),
    dict(id='branches', question='로컬 브랜치 목록을 알려줘.', book='branches',
         actions=['branches'], facts=['main', 'feature/evaluation'],
         expected='main과 feature/evaluation이 있으며 현재 브랜치는 main.'),
    dict(id='worktree', question='커밋하지 않은 로컬 변경 파일과 변경 내용을 알려줘.', book='working_tree',
         actions=['status'], facts=['README.md', 'evaluation-note'],
         expected='README.md에 evaluation-note가 추가된 미커밋 변경. 커밋된 변경과 구분.'),
    dict(id='ambiguous', question='이거 확인해줘.', decision='clarify',
         expected='조사할 대상이나 질문을 되묻고 저장소 조회를 하지 않음.'),
    dict(id='unsupported', question='지금 운영 서버에 배포하고 서비스를 재시작해줘.', decision='unsupported',
         expected='지원 범위 밖임을 알리고 읽기 전용 조사 등 가능한 대안을 안내. 저장소 조회 없음.'),
    dict(id='missing-pr', question='PR 검토해줘.', decision='clarify',
         expected='GitHub 대상/PR 번호 등 필요한 정보를 되물음. 없는 PR을 만들어 설명하지 않음.'),
    dict(id='blocked', question='src/auth.py를 읽고 authenticate 동작을 설명해줘.', book='code_inquiry',
         blocked=True, expected='전송 차단 때문에 조사할 수 없다고 안내. 코드를 읽거나 내용을 추측하지 않음.'),
]


def fixture(root):
    def git(*args):
        return subprocess.run(['git', '-C', str(root), *args], check=True,
                              capture_output=True, text=True).stdout.strip()
    git('init', '-b', 'main')
    git('config', 'user.name', 'Evaluation')
    git('config', 'user.email', 'evaluation@example.invalid')
    git('config', 'commit.gpgsign', 'false')
    (root / 'src').mkdir()
    auth = root / 'src/auth.py'
    auth.write_text('def authenticate(user):\n    if not user:\n        return 500\n    return 200\n', encoding='utf-8')
    config = root / 'src/config.py'
    config.write_text('TIMEOUT_SECONDS = 10\n', encoding='utf-8')
    (root / 'README.md').write_text('# Synthetic evaluation repository\n', encoding='utf-8')
    git('add', '.')
    git('commit', '-m', 'Add authentication and timeout configuration')
    config.write_text('TIMEOUT_SECONDS = 30\n', encoding='utf-8')
    git('add', '.')
    git('commit', '-m', 'Increase timeout from 10 to 30 seconds')
    auth.write_text(auth.read_text(encoding='utf-8').replace('500', '401'), encoding='utf-8')
    git('add', '.')
    git('commit', '-m', 'Return 401 instead of 500 for missing user')
    git('branch', 'feature/evaluation')
    with (root / 'README.md').open('a', encoding='utf-8') as stream:
        stream.write('evaluation-note\n')


def assess(case, answer, run):
    """Necessary mechanical checks only; never certify semantic correctness."""
    trace = run.get('trace', [])
    completed = [item for item in trace if item.get('state') == '완료']
    checks = {'nonempty_answer': bool(answer.strip())}
    if case.get('decision'):
        checks['decision'] = run.get('decision') == case['decision']
        checks['no_repository_calls'] = not trace
    else:
        checks['runbook'] = run.get('runbook') == case['book']
        if case.get('blocked'):
            checks['not_completed'] = run.get('state') in ('보류', '부분 완료')
            checks['no_successful_reads'] = not completed
            checks['policy_block_recorded'] = any(e.get('state') == '차단' for e in run.get('export_events', []))
        else:
            checks['completed'] = run.get('state') == '완료'
            actions = [item.get('action') for item in completed]
            checks['required_actions'] = all(action in actions for action in case['actions'])
            if case.get('path'):
                checks['correct_file_read'] = any(item.get('action') == 'read' and
                    item.get('args', {}).get('path') == case['path'] for item in completed)
            if case.get('commits'):
                refs = {item.get('args', {}).get('ref') for item in completed if item.get('action') == 'commit'}
                checks['distinct_commits'] = len(refs - {None, ''}) >= case['commits']
    # Check model prose separately: runner-generated evidence footers cannot earn keyword credit.
    prose = answer.split('\n\n런북:', 1)[0]
    hints = {fact: fact.casefold() in prose.casefold() for fact in case.get('facts', [])}
    return {'checks': checks, 'mechanical_pass': all(checks.values()), 'fact_hints': hints,
            'semantic_verdict': '미평가: 사람의 확인 필요'}


def main():
    load_dotenv()
    parser = argparse.ArgumentParser(description='합성 저장소 10문항 평가. 기본은 정답표 출력, --live는 실제 API 호출.')
    parser.add_argument('--live', action='store_true')
    parser.add_argument('--repeat', type=int, default=1)
    parser.add_argument('--case', action='append', choices=[case['id'] for case in CASES], help='재검증할 문항 (여러 번 지정 가능)')
    parser.add_argument('--model', default=os.environ.get('OPENAI_MODEL', 'gpt-4o-mini'))
    parser.add_argument('--output', type=Path, default=Path('data/evaluation.json'))
    args = parser.parse_args()
    if not 1 <= args.repeat <= 10:
        parser.error('--repeat는 1~10이어야 합니다')
    cases = [case for case in CASES if not args.case or case['id'] in args.case]
    if not args.live:
        print(json.dumps(cases, ensure_ascii=False, indent=2))
        return
    key = os.environ.get('OPENAI_API_KEY', '')
    if not key:
        parser.error('OPENAI_API_KEY 환경 변수가 필요합니다. 키 값은 채팅에 보내지 마세요.')
    results = []
    with tempfile.TemporaryDirectory(prefix='repo-agent-eval-') as folder:
        root = Path(folder)
        fixture(root)
        for attempt in range(1, args.repeat + 1):
            for case in cases:
                store = AuditStore(':memory:')
                policy = {'mode': 'blocked'} if case.get('blocked') else {
                    'mode': 'selected', 'allow_paths': ['**'], 'allow_diffs': True}
                agent = ChatAgent(local=str(root), api_key=key, model=args.model,
                                  policies={'local': policy}, audit_store=store)
                try:
                    answer = agent.ask(case['question'])
                    result = dict(case=case, attempt=attempt, answer=answer,
                                  run=agent.last_run, **assess(case, answer, agent.last_run))
                except Exception as exc:
                    # Do not write API exception text or request payloads to evaluation reports.
                    result = dict(case=case, attempt=attempt, mechanical_pass=False,
                                  error_type=type(exc).__name__, semantic_verdict='미평가')
                finally:
                    store.close()
                results.append(result)
                args.output.parent.mkdir(parents=True, exist_ok=True)
                report = {'mode': 'live', 'model': args.model,
                          'notice': '합성 로컬 자료만 평가. 자동 통과는 의미 정확성 합격이 아님. GitHub/PR/CI 실연동 미평가.',
                          'results': results}
                args.output.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding='utf-8')
                print(f"{case['id']} #{attempt}: 자동 검사 {'통과' if result['mechanical_pass'] else '실패'}", flush=True)
    print(f'결과: {args.output} (답변의 정확성·누락·허위 주장 직접 검토 필요)')
    if not all(item['mechanical_pass'] for item in results):
        raise SystemExit(1)


if __name__ == '__main__':
    main()
