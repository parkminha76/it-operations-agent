"""Read-only live PR/CI evaluation against an explicitly selected public repository."""
import argparse
import copy
import json
import os
from pathlib import Path
import time

from agent import ChatAgent, GitHubRepo
from audit import AuditStore
from errors import ServiceError
from security import redact
from settings import load_dotenv


def main():
    load_dotenv()
    parser = argparse.ArgumentParser(description='공개 GitHub PR·실패 CI의 실제 런북 평가 (API 비용 발생)')
    parser.add_argument('--repo', required=True)
    parser.add_argument('--pr', type=int)
    parser.add_argument('--run-id', type=int)
    parser.add_argument('--output', type=Path, default=Path('data/github_evaluation.json'))
    args = parser.parse_args()
    if not (args.pr or args.run_id) or any(value is not None and value <= 0 for value in (args.pr, args.run_id)):
        parser.error('양수인 --pr 또는 --run-id를 하나 이상 지정하세요')
    key, token = os.getenv('OPENAI_API_KEY', ''), os.getenv('GITHUB_TOKEN', '')
    if not key:
        parser.error('OPENAI_API_KEY를 .env 또는 환경 변수에 등록하세요')
    repo = GitHubRepo(args.repo, token)
    if repo.get().get('private') is not False:
        parser.error('이 평가 도구는 공개 저장소만 지원합니다')
    policy = {'mode': 'selected', 'allow_paths': ['**'], 'allow_diffs': True,
              'allow_issue_text': True, 'allow_review_text': True, 'allow_ci_logs': True}
    report = {'repository': repo.repo, 'model': os.getenv('OPENAI_MODEL', 'gpt-4o-mini'),
              'github_token_configured': bool(token), 'results': []}
    cases = []
    if args.pr:
        cases.append(('pr_review', f'PR #{args.pr}의 변경 내용과 위험 요소, 테스트에서 확인할 점을 검토해줘.'))
    if args.run_id:
        cases.append(('ci_failure', f'GitHub Actions 실행 ID {args.run_id}의 CI 실패 원인을 로그 근거로 조사해줘.'))
    for book, question in cases:
        store = AuditStore(':memory:')
        agent = ChatAgent(github=repo.repo, api_key=key, github_token=token, model=report['model'],
                          policies={'github': policy}, audit_store=store)
        evidence = []
        inspect = agent.inspect
        def capture(source, backend, action, **kwargs):
            value = inspect(source, backend, action, **kwargs)
            # Only data already checked by the export guard is retained for reviewing answers.
            evidence.append(copy.deepcopy({'source': source, 'action': action, 'args': kwargs, 'result': value}))
            return value
        agent.inspect = capture
        start = time.monotonic()
        result = {'expected_runbook': book, 'question': question}
        try:
            result['answer'] = agent.ask(question, progress=lambda text: print(text, flush=True))
        except Exception as exc:
            result['error'] = str(exc) if isinstance(exc, ServiceError) else type(exc).__name__
        finally:
            result.update(run=agent.last_run, evidence=evidence, seconds=round(time.monotonic() - start, 2),
                          audit=store.read_run(agent.run_id) if agent.run_id else {})
            store.close()
        actions = {row['action'] for row in evidence}
        required = ({'pr_details', 'pr_files', 'pr_discussion', 'read', 'pr_snapshot'} if book == 'pr_review'
                    else {'ci_run', 'ci_jobs', 'ci_logs', 'commit', 'read', 'ci_snapshot'})
        result['mechanical_pass'] = (agent.last_run.get('runbook') == book and
                                     agent.last_run.get('state') == '완료' and required <= actions)
        result['semantic_verdict'] = '미평가: 근거와 실제 답변 대조 필요'
        report['results'].append(result)
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(redact(json.dumps(report, ensure_ascii=False, indent=2), (key, token)), encoding='utf-8')
        print(f"{book}: {agent.last_run.get('state')} / 근거 자동검사 {result['mechanical_pass']}", flush=True)
    print(f'결과: {args.output}')
    if not all(row['mechanical_pass'] for row in report['results']):
        raise SystemExit(1)


if __name__ == '__main__':
    main()
