"""Bounded, read-only GitHub investigation endpoints. No artifacts are written to disk."""
import urllib.error
import urllib.parse
import urllib.request
from errors import service_error

FAILED = {'failure', 'timed_out', 'startup_failure', 'action_required'}


def positive(value):
    if type(value) is not int or value <= 0:
        raise ValueError('양의 정수 ID가 필요합니다')
    return value


def pr_identity(data):
    return {'number': data['number'], 'head_sha': data['head']['sha'], 'base_sha': data['base']['sha'],
            'head_ref': data['head']['ref'], 'base_ref': data['base']['ref'], 'state': data['state'],
            'url': data['html_url'], 'changed_files': data.get('changed_files', 0)}


def check_pr(repo, number, head, base):
    data = repo.get(f'/pulls/{positive(number)}')
    if data['head']['sha'] != head or data['base']['sha'] != base:
        raise RuntimeError('PR 조사 도중 대상 커밋이 변경되었습니다')
    return data


def inspect_github(repo, action, **args):
    if action in ('pr_details', 'pr_snapshot'):
        raw = repo.get(f"/pulls/{positive(args['number'])}")
        data = pr_identity(raw)
        if action == 'pr_details':
            data.update(title=raw.get('title') or '', body=raw.get('body') or '')
        return data
    if action == 'pr_files':
        number = positive(args['number'])
        check_pr(repo, number, args['expected_head'], args['expected_base'])
        files = []
        for page in range(1, 4):
            batch = repo.get(f'/pulls/{number}/files', per_page=100, page=page)
            files.extend(batch)
            if len(batch) < 100:
                break
        raw = check_pr(repo, number, args['expected_head'], args['expected_base'])
        return {'files': files, 'truncated': raw.get('changed_files', len(files)) > len(files) or len(files) >= 300,
                'scope': 'PR 변경 파일 최대 300개. base/head SHA 재검사. 바이너리·누락 patch는 미분석.'}
    if action == 'pr_discussion':
        number = positive(args['number'])
        result = {'scope': '대화·리뷰·인라인 댓글을 각각 첫 100건까지 조회. 오래된 리뷰는 현재 코드와 구분.'}
        endpoints = {'conversation': f'/issues/{number}/comments', 'reviews': f'/pulls/{number}/reviews',
                     'inline': f'/pulls/{number}/comments'}
        for key, endpoint in endpoints.items():
            rows = repo.get(endpoint, per_page=100)
            result[key] = [{k: row[k] for k in ('body', 'state', 'html_url', 'path', 'line', 'commit_id', 'original_commit_id', 'created_at', 'submitted_at') if k in row} for row in rows]
            if len(rows) >= 100:
                result['truncated'] = True
        return result
    if action in ('ci_run', 'ci_snapshot'):
        run_id = args.get('run_id', 0)
        if run_id:
            data = repo.get(f'/actions/runs/{positive(run_id)}')
        else:
            rows = repo.get('/actions/runs', status='completed', per_page=20)['workflow_runs']
            data = next((row for row in rows if row.get('conclusion') in FAILED), None)
            if data is None:
                return {}
        result = {k: data[k] for k in ('id', 'head_sha', 'head_branch', 'status', 'conclusion', 'run_attempt', 'path', 'event', 'html_url') if k in data}
        if not result.get('path') and data.get('workflow_id'):
            result['path'] = repo.get(f"/actions/workflows/{positive(data['workflow_id'])}")['path']
        result['scope'] = '지정한 실행 ID' if run_id else '최근 완료 실행 20건 안에서 가장 최근 실패 선택'
        return result
    if action == 'ci_jobs':
        run_id, attempt = positive(args['run_id']), positive(args['attempt'])
        data = repo.get(f'/actions/runs/{run_id}/attempts/{attempt}/jobs', per_page=100)
        return {'jobs': [{k: row[k] for k in ('id', 'name', 'head_sha', 'status', 'conclusion', 'html_url', 'steps') if k in row} for row in data['jobs']],
                'scope': f'실행 시도 {attempt}의 작업 최대 100개', 'truncated': data.get('total_count', 0) > len(data['jobs'])}
    if action == 'ci_logs':
        job_id = positive(args['job_id'])
        job = repo.get(f'/actions/jobs/{job_id}')
        if job.get('run_id') != args['run_id'] or job.get('head_sha') != args['expected_head']:
            raise RuntimeError('실패 작업과 실행 대상이 일치하지 않습니다')
        return {'job_id': job_id, 'text': download_job_log(repo, job_id)}
    raise ValueError('지원하지 않는 조사 도구')


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def download_job_log(repo, job_id):
    """Get the signed URL without following it with a GitHub credential header."""
    opener = urllib.request.build_opener(NoRedirect())
    headers = {'Accept': 'application/vnd.github+json', 'User-Agent': 'repository-chat'}
    if repo.token:
        headers['Authorization'] = 'Bearer ' + repo.token
    request = urllib.request.Request(f'https://api.github.com/repos/{repo.repo}/actions/jobs/{positive(job_id)}/logs', headers=headers)
    service = 'GitHub'
    try:
        try:
            response = opener.open(request, timeout=30)
        except urllib.error.HTTPError as exc:
            if exc.code != 302:
                raise
            location = exc.headers.get('Location', '')
            exc.close()
            url = urllib.parse.urlsplit(location)
            host = url.hostname or ''
            allowed = host in ('github.com', 'api.github.com', 'objects.githubusercontent.com') or host.endswith(('.blob.core.windows.net', '.actions.githubusercontent.com'))
            if url.scheme != 'https' or not allowed or url.username or url.password or url.port not in (None, 443):
                raise RuntimeError('지원하지 않는 로그 다운로드 주소입니다')
            # The second request deliberately has no Authorization header; redirects remain disabled.
            service = 'GitHub 로그 저장소'
            response = opener.open(urllib.request.Request(location, headers={'User-Agent': 'repository-chat'}), timeout=30)
        with response:
            body = response.read(1024 * 1024 + 1)
        if len(body) > 1024 * 1024:
            raise RuntimeError('로그가 1MiB 한도를 초과했습니다. 오류 로그 입력에 필요한 구간만 제공하세요')
        return body.decode('utf-8', errors='replace')
    except urllib.error.HTTPError as exc:
        error = service_error(exc, service, bool(repo.token))
        exc.close()
        raise error from None
    except (urllib.error.URLError, OSError) as exc:
        raise service_error(exc, 'GitHub 로그', bool(repo.token)) from None
    except ValueError:
        raise RuntimeError('로그 다운로드 실패. Actions 읽기 권한과 로그 보관 상태를 확인하세요') from None
