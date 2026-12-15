"""Run the explicitly approved PR/CI integration test once, without write retries."""
import base64
import json
from pathlib import Path
import time

from agent import GitHubRepo, api
from audit import AuditStore
from settings import load_dotenv
from write_actions import WriteService, validate


def main():
    path = Path('data/approved_pr_ci_results.json')
    with path.open('x', encoding='utf-8') as stream:
        json.dump({'state': 'reserved'}, stream)
    values = {}
    load_dotenv(environ=values)
    repo = GitHubRepo('parkminha76/test-actions', values.get('GITHUB_TOKEN', ''))
    store = AuditStore()
    report = {'repository': repo.repo, 'state': 'running', 'mutations': [], 'actions': []}

    def save():
        path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding='utf-8')

    def post(endpoint, body):
        entry = {'endpoint': endpoint, 'state': 'intent'}
        report['mutations'].append(entry)
        save()
        result = api('https://api.github.com/repos/' + repo.repo + endpoint, repo.token, body)
        entry['state'] = 'response_received'
        save()
        return result

    def perform(kind, plan):
        run = store.begin('approved-pr-ci-live', {}, {}, False)
        service = WriteService(repo, store, (repo.token,))
        proposal = service.prepare(kind, validate(kind, plan), run)
        row = {'kind': kind, 'action_id': proposal['id'], 'state': 'prepared'}
        report['actions'].append(row)
        service.post = post
        count = len(report['mutations'])
        try:
            service.execute()
        except ValueError:
            row['before_approval_blocked'] = len(report['mutations']) == count
        else:
            raise RuntimeError('Approval boundary failed')
        service.claim(proposal['id'], proposal['digest'])
        result = service.execute()
        row.update(state=result['state'], result=result['result'], url=result.get('url'))
        count = len(report['mutations'])
        for key, operation in (
            ('duplicate_approval_blocked', lambda: service.claim(proposal['id'], proposal['digest'])),
            ('duplicate_execution_blocked', service.execute),
            ('durable_claim_blocked', lambda: store.action_claim(proposal['id'], proposal['digest'])),
        ):
            try:
                operation()
            except (ValueError, RuntimeError):
                row[key] = len(report['mutations']) == count
            else:
                raise RuntimeError('Duplicate guard failed')
        row['ledger_state'] = store.action_read(proposal['id'])['state']
        store.update(run, {'runbook': kind, 'state': result['state'], 'action_id': proposal['id']}, final=True)
        save()
        if result['state'] not in ('completed', 'submitted'):
            raise RuntimeError('Write unconfirmed; stopped without retry')
        return service, row

    def wait_completed(identifier, attempt):
        for _ in range(48):
            run = repo.get('/actions/runs/' + str(identifier))
            report['ci_latest'] = {k: run.get(k) for k in ('id', 'html_url', 'run_attempt', 'status', 'conclusion', 'head_sha')}
            save()
            if run['run_attempt'] >= attempt and run['status'] == 'completed':
                return run
            time.sleep(5)
        raise RuntimeError('Read-only wait timed out; do not resend writes')

    try:
        branch = 'codex/write-verification'
        root = repo.get()
        if root['default_branch'] != 'main':
            raise ValueError('Default branch differs from approved proposal')
        base = repo.get('/git/ref/heads/main')['object']['sha']
        if base != '07485756b068ef8acaff9c0c488568309def1ef2':
            raise ValueError('Approved main commit changed')
        existing = repo.get('/git/matching-refs/heads/' + branch)
        if any(row['ref'] == 'refs/heads/' + branch for row in existing):
            raise ValueError('Test branch already exists; no overwrite')
        workflow = repo.get('/contents/.github/workflows/test.yml', ref=base)
        expected = 'name: Hello Test\n\non:\n  workflow_dispatch: {}\n\njobs:\n  hello:\n    runs-on: ubuntu-latest\n    steps:\n      - run: echo "hello world"\n'
        if base64.b64decode(workflow['content']).decode().replace('\r\n', '\n') != expected:
            raise ValueError('Workflow changed from approved hello-world content')
        base_tree = repo.get('/git/commits/' + base)['tree']['sha']
        content = '# Agent write verification\n\nApproval-based GitHub write integration test.\n'
        blob = post('/git/blobs', {'content': content, 'encoding': 'utf-8'})
        tree = post('/git/trees', {'base_tree': base_tree, 'tree': [{'path': 'docs/agent-write-verification.md', 'mode': '100644', 'type': 'blob', 'sha': blob['sha']}]})
        commit = post('/git/commits', {'message': 'docs: add approved agent write verification fixture', 'tree': tree['sha'], 'parents': [base]})
        post('/git/refs', {'ref': 'refs/heads/' + branch, 'sha': commit['sha']})
        report['branch'] = branch
        report['head_sha'] = commit['sha']
        pr = post('/pulls', {'title': '[Agent test] Approval-based write verification', 'body': '승인 기반 GitHub 쓰기 기능을 검증하기 위한 테스트 Draft PR입니다. 문서 파일 하나만 추가하며 머지하지 않습니다.', 'head': branch, 'base': 'main', 'draft': True})
        report['pr'] = {k: pr[k] for k in ('number', 'html_url', 'draft')}
        save()
        files = repo.get('/pulls/' + str(pr['number']) + '/files')
        assert len(files) == 1 and files[0]['filename'] == 'docs/agent-write-verification.md' and files[0]['status'] == 'added'
        assert pr['draft'] and pr['head']['sha'] == commit['sha']
        perform('github_pr_comment', {'pr_number': pr['number'], 'write_params': {'body': '승인 기반 PR 리뷰 댓글 등록 테스트입니다. 코드 승인이나 변경 요청을 의미하지 않습니다.'}})
        before = {row['id'] for row in repo.get('/actions/workflows/test.yml/runs', per_page=100)['workflow_runs']}
        post('/actions/workflows/test.yml/dispatches', {'ref': 'main'})
        candidates = []
        for _ in range(24):
            candidates = [row for row in repo.get('/actions/workflows/test.yml/runs', per_page=100)['workflow_runs'] if row['id'] not in before and row['event'] == 'workflow_dispatch' and row['head_branch'] == 'main' and row['head_sha'] == base]
            if candidates:
                break
            time.sleep(5)
        if len(candidates) != 1:
            raise RuntimeError('New CI target is missing or ambiguous; no rerun')
        identifier = candidates[0]['id']
        report['new_ci_id'] = identifier
        first = wait_completed(identifier, 1)
        report['initial_ci_conclusion'] = first['conclusion']
        service, row = perform('github_ci_rerun', {'run_id': identifier, 'write_params': {'failed_only': False}})
        final = wait_completed(identifier, first['run_attempt'] + 1)
        if service.proposal['state'] == 'submitted':
            result = service.verify()
            row.update(state=result['state'], result=result['result'], url=result.get('url'), ledger_state=store.action_read(service.proposal['id'])['state'])
        assert final['run_attempt'] == first['run_attempt'] + 1
        report['state'] = 'verified'
        print(json.dumps(report, ensure_ascii=True), flush=True)
    except Exception:
        report['state'] = 'stopped_no_retry'
        raise
    finally:
        save()
        store.close()


if __name__ == '__main__':
    main()
