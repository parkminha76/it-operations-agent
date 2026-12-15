"""One approved live test; deliberately refuses a second invocation."""
import base64
import json
from pathlib import Path

from agent import GitHubRepo
from audit import AuditStore
from settings import load_dotenv
from write_actions import WriteService, validate


def main():
    destination = Path('data/approved_live_write_results.json')
    destination.parent.mkdir(exist_ok=True)
    # Reserve before any request: never replay this test after an uncertain result.
    with destination.open('x', encoding='utf-8') as stream:
        json.dump({'state': 'reserved'}, stream)
    values = {}
    load_dotenv(environ=values)
    repo = GitHubRepo('parkminha76/test-actions', values.get('GITHUB_TOKEN', ''))
    store = AuditStore()
    report = {'repository': repo.repo, 'state': 'running', 'mutation_calls': 0, 'actions': []}

    def save():
        destination.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding='utf-8')

    def perform(kind, plan):
        run = store.begin('approved-live-write-test', {}, {}, False)
        service = WriteService(repo, store, (repo.token,))
        proposal = service.prepare(kind, validate(kind, plan), run)
        row = {'kind': kind, 'action_id': proposal['id'], 'state': 'prepared'}
        report['actions'].append(row)
        save()
        original_post = service.post

        def counted_post(path, body):
            report['mutation_calls'] += 1
            save()
            return original_post(path, body)

        service.post = counted_post
        before = report['mutation_calls']
        try:
            service.execute()
        except ValueError:
            row['before_approval_blocked'] = report['mutation_calls'] == before
        else:
            raise RuntimeError('Approval boundary failed')
        service.claim(proposal['id'], proposal['digest'])
        result = service.execute()
        row.update(state=result['state'], result=result['result'], url=result.get('url'))
        before = report['mutation_calls']
        for name, operation in (
            ('duplicate_approval_blocked', lambda: service.claim(proposal['id'], proposal['digest'])),
            ('duplicate_execution_blocked', service.execute),
            ('durable_claim_blocked', lambda: store.action_claim(proposal['id'], proposal['digest'])),
        ):
            try:
                operation()
            except (ValueError, RuntimeError):
                row[name] = report['mutation_calls'] == before
            else:
                raise RuntimeError('Duplicate boundary failed')
        row['ledger_state'] = store.action_read(proposal['id'])['state']
        store.update(run, {'runbook': kind, 'state': result['state'], 'action_id': proposal['id']}, final=True)
        save()
        if result['state'] not in ('completed', 'submitted'):
            raise RuntimeError('Stopped after unconfirmed action; no automatic retry')
        return service

    try:
        ci = repo.get('/actions/runs/32986214308')
        if ci['run_attempt'] != 1 or ci['head_sha'] != '0153f1882edb0154b3701871f0298b038b325aa3':
            raise ValueError('CI differs from the approved proposal')
        workflow = repo.get('/contents/.github/workflows/test.yml', ref=ci['head_sha'])
        text = base64.b64decode(workflow['content']).decode()
        expected = 'name: Hello Test\n\non:\n  workflow_dispatch: {}\n\njobs:\n  hello:\n    runs-on: ubuntu-latest\n    steps:\n      - run: echo "hello world"\n'
        if text.replace('\r\n', '\n') != expected:
            raise ValueError('Workflow differs from approved hello-world test')
        created = perform('github_issue_create', {'write_params': {
            'title': '[Agent test] 승인 기반 GitHub 쓰기 기능 확인',
            'body': 'GitHub 에이전트의 처리안 → 사용자 승인 → 실제 반영 → 결과 확인 흐름을 검증하기 위한 테스트 이슈입니다.\n실제 장애나 개발 요청이 아닙니다.',
        }})
        issue_number = created.remote['number']
        report['issue_number'] = issue_number
        perform('github_issue_update', {'write_params': {
            'issue_number': issue_number, 'labels': ['question'], 'assignees': ['parkminha76'],
        }})
        perform('github_ci_rerun', {'run_id': 32986214308, 'write_params': {'failed_only': False}})
        issue = repo.get('/issues/' + str(issue_number))
        ci = repo.get('/actions/runs/32986214308')
        report['issue_verification'] = {'url': issue['html_url'], 'title': issue['title'],
            'labels': [x['name'] for x in issue['labels']], 'assignees': [x['login'] for x in issue['assignees']]}
        report['ci_verification'] = {k: ci[k] for k in ('html_url', 'run_attempt', 'status', 'conclusion', 'head_sha')}
        report['state'] = 'verified'
    finally:
        save()
        store.close()
    print(json.dumps(report, ensure_ascii=True))


if __name__ == '__main__':
    main()
