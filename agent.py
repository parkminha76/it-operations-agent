"""Repository investigations and GitHub write proposals; mutations require separate UI approval."""
import argparse
import base64
import json
import os
from pathlib import Path, PurePosixPath
import re
import subprocess
import urllib.error
import urllib.parse
import urllib.request
from audit import AuditStore, repository_id
from errors import ServiceError, service_error
from security import ExportGuard, TransmissionPolicy, TransmissionBlocked, check_value

LIMIT = 18000


def api(url, token='', data=None):
    service = 'GitHub' if urllib.parse.urlsplit(url).hostname == 'api.github.com' else 'OpenAI'
    if token and re.search(r'[\x00-\x20\x7f]',token):
        raise ServiceError(service,'authentication','키·토큰에 공백이나 줄바꿈이 들어 있습니다. 설정에서 다시 입력하세요.')
    headers = {'Accept': 'application/vnd.github+json', 'User-Agent': 'repository-chat', 'Content-Type': 'application/json'}
    if token:
        headers['Authorization'] = 'Bearer ' + token
    req = urllib.request.Request(url, headers=headers, data=None if data is None else json.dumps(data).encode())
    try:
        with urllib.request.urlopen(req, timeout=60) as response:
            body = response.read()
            status=getattr(response,'status',None)
            if not body and (status in (202,204) or (status==201 and service=='GitHub' and data is not None)):
                return {}
            return json.loads(body)
    except urllib.error.HTTPError as exc:
        error = service_error(exc, service, bool(token))
        exc.close()
        raise error from None
    except (urllib.error.URLError, OSError, json.JSONDecodeError, UnicodeError) as exc:
        raise service_error(exc, service, bool(token)) from None


def clipped(text, limit=LIMIT):
    return text if len(text) <= limit else text[:limit] + '\n[결과 잘림: 조회 범위를 좁혀주세요]'


def safe_path(value):
    if not isinstance(value, str) or not value or '\\' in value or ':' in value:
        raise ValueError('저장소 내부 상대 경로만 사용할 수 있습니다')
    parts = PurePosixPath(value).parts
    if not parts or any(p.lower() in ('.git', '..') for p in parts) or value.startswith('/'):
        raise ValueError('저장소 외부 또는 .git 접근 금지')
    name = parts[-1].lower()
    if name.startswith('.env') or name in ('credentials', 'id_rsa', 'id_ed25519') or name.endswith(('.pem', '.key', '.p12', '.db')):
        raise ValueError('인증·키·DB 파일은 조회에서 제외합니다')
    return value


def safe_ref(value):
    if not re.fullmatch(r'[A-Za-z0-9_./@~^+-]{1,160}', value) or value.startswith('-'):
        raise ValueError('유효한 브랜치 또는 커밋을 입력하세요')
    return value


def git(root, *args):
    env = dict(os.environ, GIT_OPTIONAL_LOCKS='0', GIT_TERMINAL_PROMPT='0')
    try:
        result = subprocess.run(['git', '-c', 'core.quotePath=false', '--no-pager', '-C', str(root), *args],
                                capture_output=True, encoding='utf-8', errors='replace', timeout=25, env=env)
    except FileNotFoundError:
        raise RuntimeError('Git을 설치하고 다시 실행하세요') from None
    if result.returncode:
        raise RuntimeError(clipped(result.stderr.strip(), 1500))
    return result.stdout


class LocalRepo:
    def __init__(self, path):
        candidate = Path(path).expanduser().resolve()
        if not candidate.is_dir():
            raise ValueError('존재하는 프로젝트 폴더를 선택하세요')
        self.root = Path(git(candidate, 'rev-parse', '--show-toplevel').strip()).resolve()

    def files(self, ref=''):
        # Include untracked source files, but respect .gitignore.
        paths = (git(self.root, 'ls-tree', '-r', '-z', '--name-only', safe_ref(ref), '--') if ref else
                 git(self.root, 'ls-files', '-z', '--cached', '--others', '--exclude-standard')).split('\0')
        result = []
        for path in paths:
            try:
                if path:
                    safe_path(path)
                    result.append(path)
            except ValueError:
                pass
        return sorted(set(result))

    def read(self, path, ref=''):
        safe_path(path)
        if ref:
            if path not in self.files(ref):
                raise ValueError('지정 커밋에 허용된 파일이 없습니다')
            text = git(self.root, 'show', '--no-ext-diff', '--no-textconv', safe_ref(ref) + ':' + path)
            if len(text.encode('utf-8')) > 200000 or '\0' in text:
                raise ValueError('200KB 이하 텍스트 파일만 읽을 수 있습니다')
            return '\n'.join(f'{n}: {line}' for n, line in enumerate(text.splitlines(), 1))
        target = (self.root / path).resolve()
        if not target.is_relative_to(self.root) or path not in self.files():
            raise ValueError('허용된 저장소 파일이 아닙니다')
        if target.stat().st_size > 200000:
            raise ValueError('200KB 초과 파일은 읽지 않습니다')
        text = target.read_text(encoding='utf-8')
        if '\0' in text:
            raise ValueError('바이너리 파일은 읽지 않습니다')
        return '\n'.join(f'{n}: {line}' for n, line in enumerate(text.splitlines(), 1))

    def export_read(self, policy, path, ref=''):
        policy.require(path)
        if ref:
            mode = git(self.root, 'ls-tree', safe_ref(ref), '--', ':(literal)' + path).split(' ', 1)[0]
            if mode not in ('100644', '100755'):
                raise TransmissionBlocked('심볼릭 링크·서브모듈의 내용은 전송하지 않습니다.')
        else:
            resolved = (self.root / path).resolve()
            if not resolved.is_relative_to(self.root):
                raise TransmissionBlocked('저장소 외부 파일은 전송하지 않습니다.')
            policy.require(resolved.relative_to(self.root).as_posix())
        return self.read(path, ref)

    def export_commit(self, policy, ref):
        sha = git(self.root, 'rev-parse', '--verify', safe_ref(ref or 'HEAD') + '^{commit}').strip()
        parents = git(self.root, 'rev-list', '--parents', '-n', '1', sha).split()
        revisions = [parents[1], sha] if len(parents) > 1 else [sha]
        tokens = git(self.root, 'diff-tree', '--root', '--no-commit-id', '--name-status', '-r', '-z', '-M', *revisions, '--').split('\0')
        files, excluded, i = [], 0, 0
        while i < len(tokens) and tokens[i]:
            status, filename = tokens[i], tokens[i + 1]
            i += 2
            previous = filename if status.startswith(('R', 'C')) else ''
            if previous:
                filename = tokens[i]
                i += 1
            if not policy.permits(filename) or (previous and not policy.permits(previous)):
                excluded += 1
                continue
            paths = [':(literal)' + p for p in (previous, filename) if p]
            if len(parents) > 1:
                patch = git(self.root, 'diff', '--no-ext-diff', '--no-textconv', parents[1], sha, '--', *paths)
            else:
                patch = git(self.root, 'show', '--format=', '--no-ext-diff', '--no-textconv', sha, '--', *paths)
            files.append({'filename': filename, 'previous_filename': previous, 'status': status, 'patch': patch})
        return {'sha': sha, 'files': files, 'excluded_files': excluded,
                'scope': '마지막 커밋과 첫 부모 비교. rename은 이전·새 경로 모두 허용된 경우만 포함.'}

    def export_status(self, policy):
        tokens = git(self.root, 'status', '--porcelain=v1', '-z', '--untracked-files=normal').split('\0')
        files, i, excluded = [], 0, 0
        while i < len(tokens) and tokens[i]:
            status, path = tokens[i][:2], tokens[i][3:]
            i += 1
            previous = ''
            if 'R' in status or 'C' in status:
                previous = tokens[i]
                i += 1
            content = policy.mode == 'selected'
            if not policy.permits(path, content) or (previous and not policy.permits(previous, content)):
                excluded += 1
                continue
            files.append({'filename': path, 'previous_filename': previous, 'status': status})
        patches = []
        if policy.mode == 'selected' and policy.allow_diffs:
            # Resolve aliases before Git can read their target into a patch.
            paths = []
            for row in files:
                for path in (row['filename'], row['previous_filename']):
                    if not path:
                        continue
                    target = (self.root / path).resolve()
                    if not target.is_relative_to(self.root) or not policy.permits(target.relative_to(self.root).as_posix()):
                        raise TransmissionBlocked('변경 파일의 실제 경로가 전송 범위 밖입니다.')
                    paths.append(':(literal)' + path)
            if paths:
                try:
                    git(self.root, 'rev-parse', '--verify', 'HEAD')
                    patches.append(git(self.root, 'diff', '--no-ext-diff', '--no-textconv', 'HEAD', '--', *paths))
                except RuntimeError:
                    patches.append(git(self.root, 'diff', '--cached', '--no-ext-diff', '--no-textconv', '--', *paths))
        return {'files': files, 'patches': patches, 'excluded_files': excluded,
                'scope': '정책으로 필터링한 변경 목록. 새 파일 내용은 미조회. diff 전송이 꺼져 있으면 내용은 미전송.'}

    def export_branches(self):
        rows = git(self.root, 'for-each-ref', '--format=%(refname:short)%00%(objectname)', 'refs/heads', 'refs/remotes').splitlines()
        return [dict(zip(('name', 'sha'), row.split('\0', 1))) for row in rows]

    def run(self, action, query='', path='', ref='', count=5):
        count = max(1, min(int(count), 20))
        if action == 'context':
            try:
                branch = git(self.root, 'symbolic-ref', '--short', 'HEAD').strip()
            except RuntimeError:
                branch = 'detached HEAD'
            try:
                sha = git(self.root, 'rev-parse', '--verify', safe_ref(ref or 'HEAD') + '^{commit}').strip()
            except RuntimeError:
                if ref:
                    raise
                sha = ''
            return {'target': str(self.root), 'branch': branch, 'ref': ref or 'HEAD', 'sha': sha,
                    'file_scope': '지정 커밋의 파일' if ref else '현재 작업 폴더 (미커밋 변경 포함)'}
        if action == 'commits':
            return git(self.root, 'log', f'-{count}', '--date=iso-strict', '--format=%H | %aI | %an | %s', safe_ref(ref or 'HEAD'), '--')
        if action == 'commit':
            return git(self.root, 'show', '--no-ext-diff', '--no-textconv', '--format=fuller', '--stat', '--patch', safe_ref(ref or 'HEAD'), '--')
        if action == 'files':
            return '\n'.join(p for p in self.files(ref) if query.casefold() in p.casefold())
        if action == 'read':
            return (f'{path} @ {ref}' if ref else str(self.root / path)) + '\n' + self.read(path, ref)
        if action == 'search':
            if not query:
                raise ValueError('검색어가 필요합니다')
            hits = []
            for filename in self.files(ref)[:2000]:
                try:
                    for line in self.read(filename, ref).splitlines():
                        if query.casefold() in line.casefold():
                            hits.append(f'{filename}:{line}')
                            if len(hits) >= 60:
                                return '\n'.join(hits) + '\n[60개 결과 한도]'
                except (OSError, UnicodeError, ValueError):
                    continue
            return '\n'.join(hits) or '검색 결과 없음 (허용된 파일 최대 2000개 검사)'
        if action == 'status':
            status = git(self.root, 'status', '--short', '--branch')
            try:
                git(self.root, 'rev-parse', '--verify', 'HEAD')
            except RuntimeError:
                return status + '\n아직 커밋이 없습니다. 새 파일은 files/read로 확인하세요.'
            return status + '\n커밋하지 않은 변경:\n' + git(self.root, 'diff', '--no-ext-diff', '--no-textconv', 'HEAD', '--')
        if action == 'branches':
            return git(self.root, 'branch', '-avv')
        raise ValueError('로컬은 commits/commit/files/read/search/status/branches만 지원합니다')


class GitHubRepo:
    def __init__(self, url, token=''):
        match = re.fullmatch(r'(?:https://github\.com/)?([\w.-]+/[\w.-]+?)(?:\.git)?/?', url.strip())
        if not match:
            raise ValueError('https://github.com/owner/repo 형식으로 입력하세요')
        self.repo, self.token = match[1], token

    def get(self, endpoint='', **params):
        suffix = '?' + urllib.parse.urlencode(params) if params else ''
        return api(f'https://api.github.com/repos/{self.repo}{endpoint}{suffix}', self.token)

    def export_read(self, policy, path, ref=''):
        policy.require(path)
        safe_ref(ref)
        data = self.get('/git/trees/' + urllib.parse.quote(ref, safe=''), recursive=1)
        item = next((x for x in data['tree'] if x['path'] == path), None)
        if not item or item.get('mode') not in ('100644', '100755') or item.get('type') != 'blob':
            raise TransmissionBlocked('확인 가능한 일반 파일만 전송합니다. 링크·서브모듈·잘린 목록의 미확인 파일은 제외합니다.')
        if item.get('size', 0) > 200000:
            raise TransmissionBlocked('200KB 초과 파일은 전송하지 않습니다.')
        blob = self.get('/git/blobs/' + item['sha'])
        if blob.get('encoding') != 'base64' or blob.get('size', 0) > 200000:
            raise TransmissionBlocked('전송 가능한 텍스트 파일이 아닙니다.')
        text = base64.b64decode(blob['content']).decode('utf-8')
        if '\0' in text or len(text.encode('utf-8')) > 200000:
            raise TransmissionBlocked('전송 가능한 텍스트 파일이 아닙니다.')
        return {'text': '\n'.join(f'{n}: {line}' for n, line in enumerate(text.splitlines(), 1)),
                'url': f'https://github.com/{self.repo}/blob/{ref}/' + urllib.parse.quote(path, safe='/')}

    def export_commit(self, policy, ref):
        data = self.get('/commits/' + urllib.parse.quote(safe_ref(ref), safe=''))
        return {'sha': data['sha'], 'files': data.get('files', [])[:30],
                'scope': 'GitHub 첫 페이지 최대 30개 파일. patch 누락·잘림 가능.'}

    def export_branches(self):
        return [{'name': row['name'], 'sha': row['commit']['sha']} for row in self.get('/branches', per_page=20)]

    def run(self, action, query='', path='', ref='', count=5):
        count = max(1, min(int(count), 20))
        ref = safe_ref(ref) if ref else ''
        if action == 'context':
            data = self.get()
            branch = ref or data['default_branch']
            try:
                commit = self.get('/commits/' + urllib.parse.quote(branch, safe=''))
            except RuntimeError as exc:
                # An empty repository has no commit to pin; other errors must remain errors.
                if ref or data.get('size') != 0 or 'HTTP 409' not in str(exc):
                    raise
                commit = {}
            return {'target': self.repo, 'branch': branch, 'default_branch': data['default_branch'],
                    'ref': branch, 'sha': commit.get('sha', ''), 'file_scope': 'GitHub 커밋의 파일'}
        if action == 'commits':
            data = self.get('/commits', per_page=count, **({'sha': ref} if ref else {}))
            return [{'sha': x['sha'], 'message': x['commit']['message'], 'date': x['commit']['author']['date'], 'url': x['html_url']} for x in data]
        if action == 'commit':
            if not ref:
                ref = self.get('/commits', per_page=1)[0]['sha']
            data = self.get('/commits/' + urllib.parse.quote(ref, safe=''))
            return {'sha': data['sha'], 'url': data['html_url'], 'message': data['commit']['message'],
                    'files': data.get('files', [])[:30], 'scope': '최대 첫 페이지 30개 파일, patch 누락·잘림 가능'}
        if action in ('files', 'search'):
            if not ref:
                ref = self.get()['default_branch']
            tree = self.get('/git/trees/' + urllib.parse.quote(ref, safe=''), recursive=1)
            paths = []
            for item in tree['tree']:
                try:
                    if item['type'] == 'blob':
                        safe_path(item['path'])
                        if query.casefold() in item['path'].casefold():
                            paths.append(item['path'])
                except ValueError:
                    pass
            return {'paths': paths[:300], 'truncated': tree.get('truncated', False) or len(paths) > 300,
                    'scope': 'GitHub 검색은 파일명 검색입니다. 코드 내용은 read로 조회하세요', 'ref': ref}
        if action == 'read':
            safe_path(path)
            data = self.get('/contents/' + urllib.parse.quote(path, safe='/'), **({'ref': ref} if ref else {}))
            if not isinstance(data, dict) or data.get('encoding') != 'base64' or data.get('size', 0) > 200000:
                raise ValueError('200KB 이하 텍스트 파일만 읽을 수 있습니다')
            text = base64.b64decode(data['content']).decode('utf-8')
            return {'url': data['html_url'], 'text': '\n'.join(f'{n}: {line}' for n, line in enumerate(text.splitlines(), 1))}
        if action in ('issues', 'pulls'):
            data = self.get('/' + action, state='all', sort='created', direction='desc', per_page=30)
            return [{'number': x['number'], 'title': x['title'], 'state': x['state'], 'body': clipped(x.get('body') or '', 2500), 'url': x['html_url']} for x in data if action == 'pulls' or 'pull_request' not in x][:count]
        if action == 'branches':
            return self.get('/branches', per_page=count)
        raise ValueError('GitHub은 commits/commit/files/read/search/issues/pulls/branches만 지원합니다')


TOOL = {'type': 'function', 'function': {'name': 'inspect_repository',
    'description': '연결한 저장소를 읽기 전용으로 조사. commits=최근 커밋, commit=커밋 diff, files=파일명 목록, read=파일 내용, search=로컬 내용/GitHub 파일명 검색, references=허용 코드 본문 최대20개 식별자 참조 검색, status=로컬 미커밋 변경, branches=브랜치, issues/pulls=GitHub 최근 항목. ref는 브랜치 또는 SHA. PR 상세·CI 조사는 전용 런북에서 실행.',
    'parameters': {'type': 'object', 'properties': {
        'source': {'type': 'string', 'enum': ['local', 'github']},
        'action': {'type': 'string', 'enum': ['commits', 'commit', 'files', 'read', 'search', 'references', 'status', 'branches', 'issues', 'pulls']},
        'query': {'type': 'string'}, 'path': {'type': 'string'}, 'ref': {'type': 'string'}, 'count': {'type': 'integer'}},
        'required': ['source', 'action'], 'additionalProperties': False}}}


class ChatAgent:
    def __init__(self, local='', github='', api_key='', github_token='', model='gpt-4o-mini', demo=False, transport=api,
                 policies=None, audit_store=None):
        self.sources = {}
        if local:
            self.sources['local'] = LocalRepo(local)
        if github:
            self.sources['github'] = GitHubRepo(github, github_token)
        self.api_key, self.model, self.demo, self.transport = api_key, model, demo, transport
        self.history = []
        self.last_run = {}
        self.tool = TOOL
        self.guard = ExportGuard(policies, (api_key, github_token))
        self.audit = audit_store
        self.run_id = None
        if not self.sources and not demo:
            raise ValueError('로컬 폴더 또는 GitHub 저장소를 연결하세요')
        if not api_key and not demo:
            raise ValueError('OpenAI API 키를 입력하세요. 키 없이 체험하려면 데모를 사용하세요')

    def complete(self, messages, **options):
        payload = {'model': self.model, 'messages': messages, **options}
        encoded = json.dumps(payload, ensure_ascii=False)
        try:
            check_value(payload, self.guard.secrets)
        except TransmissionBlocked:
            self.last_run['error_code'] = 'secret_detected'
            self.guard.events.append({'source': 'model', 'action': 'request', 'state': '차단'})
            raise
        self.persist_run()
        self.audit.event(self.run_id, 'model_request', phase=self.last_run.get('step') or 'selection', bytes=len(encoded.encode()))
        try:
            data = self.transport('https://api.openai.com/v1/chat/completions', self.api_key, payload)
        except Exception as exc:
            self.last_run['error_code'] = exc.code if isinstance(exc, ServiceError) else 'model_error'
            self.audit.event(self.run_id, 'model_result', status='실패')
            raise
        usage = data.get('usage', {})
        self.audit.event(self.run_id, 'model_result', status='완료',
                         input_tokens=int(usage.get('prompt_tokens', 0)), output_tokens=int(usage.get('completion_tokens', 0)))
        return data

    def inspect(self, source, backend, action, **args):
        from runbooks import DemoRepo
        if self.demo and isinstance(backend, DemoRepo):
            return backend.run(action, **args)
        try:
            return self.guard.inspect(source, backend, action, **args)
        except TransmissionBlocked:
            self.last_run['error_code'] = 'transmission_blocked'
            raise

    def persist_run(self, final=False):
        self.last_run['export_events'] = list(self.guard.events)
        self.last_run['id'] = self.run_id
        self.audit.update(self.run_id, self.last_run, self.guard.secrets, final=final)

    def ask(self, question, progress=lambda text: None, error_log=''):
        if not question.strip():
            raise ValueError('질문을 입력하세요')
        if not isinstance(error_log, str) or len(error_log) > 32000:
            raise ValueError('오류 로그는 32000자 이하로 입력하세요')
        self.error_log = error_log
        self.guard.error_log = error_log
        from runbooks import RunbookRunner
        self.audit = self.audit if self.audit is not None else AuditStore()
        policies = {s: self.guard.policies.get(s, TransmissionPolicy()).as_dict() for s in self.sources}
        sources = {s: repository_id(s, getattr(repo, 'root', getattr(repo, 'repo', s))) for s, repo in self.sources.items()}
        self.guard.events = []
        fingerprint = json.dumps(policies, sort_keys=True)
        if getattr(self, '_policy_fingerprint', fingerprint) != fingerprint:
            self.history = []
        self._policy_fingerprint = fingerprint
        self.last_run = {'state': '시작'}
        self.run_id = self.audit.begin(self.model, sources, policies, self.demo, self.guard.secrets)
        def tracked_progress(text):
            self.persist_run()
            progress(text)
        try:
            answer = RunbookRunner(self, question, tracked_progress).run()
        except Exception:
            self.last_run['state'] = '실패'
            self.persist_run(final=True)
            raise
        self.persist_run(final=True)
        history_answer=answer
        if self.last_run.get('action_id') and hasattr(self,'write_service'):
            history_answer+='\n승인 처리안(실행 여부는 후속 확인 필요): '+json.dumps(self.write_service.proposal['params'],ensure_ascii=False)
        self.history += [{'role': 'user', 'content': question}, {'role': 'assistant', 'content': history_answer}]
        self.history = self.history[-8:]
        return answer


def main():
    from settings import load_dotenv
    load_dotenv()
    parser = argparse.ArgumentParser(description='로컬·GitHub 저장소 대화형 에이전트')
    parser.add_argument('--demo', action='store_true')
    parser.add_argument('--port', type=int, default=8765, help='로컬 웹 서버 포트 (기본: 8765)')
    parser.add_argument('--no-browser', action='store_true', help='브라우저 자동 열기 끄기')
    parser.add_argument('--data-dir', help='전송 정책·실행 기록 저장 폴더 (기본: 프로젝트의 data)')
    args = parser.parse_args()
    from ui import launch
    launch(args.demo, args.port, not args.no_browser, args.data_dir)


if __name__ == '__main__':
    main()
