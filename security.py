"""Explicit, default-deny export rules and the shared model egress check."""
import fnmatch
import json
from pathlib import PurePosixPath
import re


class TransmissionBlocked(RuntimeError):
    pass


SECRET_PATTERNS = [
    r'-----BEGIN (?:RSA |EC |OPENSSH )?PRIVATE KEY-----',
    r'\bsk-(?:proj-)?[A-Za-z0-9_-]{16,}',
    r'\b(?:github_pat_[A-Za-z0-9_]{15,}|gh[pousr]_[A-Za-z0-9]{20,})',
    r'\b(?:AKIA|ASIA)[A-Z0-9]{16}\b',
    r'\beyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}',
    r'https?://[^\s/:@]+:[^\s/@]+@',
    r'\bBearer\s+[A-Za-z0-9._~+/-]{12,}',
]
SECRET_RE = re.compile('|'.join('(?:' + p.replace('(?i)', '') + ')' for p in SECRET_PATTERNS), re.I)
ASSIGNMENT_RE = re.compile(r'''\b(?P<name>api[_-]?key|access[_-]?token|password|passwd|client[_-]?secret|secret[_-]?key|token|secret)\s*["']?\s*[:=]\s*(?P<quote>["']?)(?P<value>[A-Za-z0-9_+/=-]{8,})''', re.I)
DENIED_DIRS = {'.git', '.aws', '.ssh', '.kube', '.streamlit', '.codex', '.agents', '.repo-chat', 'data', 'node_modules', '.venv', 'venv'}
DENIED_NAMES = {'credentials', 'id_rsa', 'id_ed25519', '.netrc', '_netrc', '.npmrc', '.pypirc', '.git-credentials',
                'secrets.toml', 'secrets.yaml', 'secrets.yml', 'secrets.json'}
DENIED_SUFFIXES = ('.pem', '.key', '.p12', '.pfx', '.db', '.sqlite', '.sqlite3', '.db-wal', '.db-shm')


def redact(text, secrets=()):
    text = str(text)
    for secret in secrets:
        if secret and len(secret) >= 8:
            text = text.replace(secret, '[REDACTED]')
    text = SECRET_RE.sub('[REDACTED]', text)
    def assignment(match):
        value = match['value']
        # Only unquoted self references and function calls are clearly expressions, not literals.
        expression = (value == match['name'] or
                      (re.fullmatch(r'[A-Za-z_]\w*', value) and text[match.end():].lstrip().startswith('(')))
        return match[0] if not match['quote'] and expression else '[REDACTED]'
    return ASSIGNMENT_RE.sub(assignment, text)


def check_text(text, secrets=()):
    if redact(text, secrets) != text:
        raise TransmissionBlocked('비밀정보로 의심되는 내용이 감지되어 모델 전송을 중단했습니다. 해당 내용을 제거하고 다시 질문하세요.')


def check_value(value, secrets=()):
    if isinstance(value, str):
        check_text(value, secrets)
    elif isinstance(value, dict):
        for key, item in value.items():
            check_text(str(key), secrets)
            check_value(item, secrets)
    elif isinstance(value, (list, tuple)):
        for item in value:
            check_value(item, secrets)


def normalize_path(path):
    if not isinstance(path, str) or not path or path.startswith('/') or '\\' in path or ':' in path or '\0' in path:
        return None
    parts = PurePosixPath(path).parts
    if not parts or any(p in ('.', '..') for p in parts):
        return None
    return '/'.join(parts)


def matches(path, pattern):
    # ** also matches zero directory levels; other patterns are repo-relative.
    return fnmatch.fnmatchcase(path.lower(), pattern.lower()) or (pattern.startswith('**/') and matches(path, pattern[3:]))


class TransmissionPolicy:
    def __init__(self, data=None):
        data = data or {}
        if not isinstance(data, dict) or set(data) - {'mode', 'allow_paths', 'exclude_paths', 'allow_diffs', 'allow_issue_text', 'allow_review_text', 'allow_ci_logs', 'allow_error_logs'}:
            raise ValueError('전송 정책 형식이 올바르지 않습니다')
        self.mode = data.get('mode', 'metadata')
        if self.mode not in ('blocked', 'metadata', 'selected'):
            raise ValueError('전송 모드를 선택하세요')
        self.allow_paths = self.patterns(data.get('allow_paths', []))
        self.exclude_paths = self.patterns(data.get('exclude_paths', []))
        self.allow_diffs = data.get('allow_diffs', False)
        self.allow_issue_text = data.get('allow_issue_text', False)
        self.allow_review_text = data.get('allow_review_text', False)
        self.allow_ci_logs = data.get('allow_ci_logs', False)
        self.allow_error_logs = data.get('allow_error_logs', False)
        if any(type(flag) is not bool for flag in (self.allow_diffs, self.allow_issue_text, self.allow_review_text, self.allow_ci_logs, self.allow_error_logs)):
            raise ValueError('전송 허용 옵션이 올바르지 않습니다')
        if self.mode == 'selected' and not self.allow_paths:
            raise ValueError('선택 경로 모드에는 허용할 파일 또는 경로 패턴이 필요합니다')

    @staticmethod
    def patterns(values):
        if not isinstance(values, list) or len(values) > 100:
            raise ValueError('경로 패턴은 최대 100개까지 입력하세요')
        result = []
        for value in values:
            if not isinstance(value, str) or not normalize_path(value) or len(value) > 300:
                raise ValueError('경로 패턴은 src/**처럼 저장소 기준 상대 경로로 입력하세요')
            if redact(value) != value:
                raise ValueError('경로 패턴에 비밀정보로 의심되는 값이 포함되어 있습니다')
            result.append(value)
        return tuple(result)

    def as_dict(self):
        return {'mode': self.mode, 'allow_paths': list(self.allow_paths), 'exclude_paths': list(self.exclude_paths),
                'allow_diffs': self.allow_diffs, 'allow_issue_text': self.allow_issue_text,
                'allow_review_text': self.allow_review_text, 'allow_ci_logs': self.allow_ci_logs, 'allow_error_logs': self.allow_error_logs}

    def permits(self, path, content=True):
        path = normalize_path(path)
        if not path or self.mode == 'blocked':
            return False
        parts = path.lower().split('/')
        name = parts[-1]
        if any(p in DENIED_DIRS for p in parts) or name.startswith(('.env', 'credentials.')) or name in DENIED_NAMES or name.endswith(DENIED_SUFFIXES):
            return False
        if any(matches(path, p) for p in self.exclude_paths):
            return False
        if not content:
            return True
        return self.mode == 'selected' and any(matches(path, p) for p in self.allow_paths)

    def require(self, path):
        if not self.permits(path):
            raise TransmissionBlocked('이 파일은 전송 허용 범위 밖입니다. 설정의 저장소별 전송 정책을 확인하세요.')


class ExportGuard:
    def __init__(self, policies=None, secrets=()):
        self.policies = {s: TransmissionPolicy(p) for s, p in (policies or {}).items()}
        self.secrets = tuple(secret for secret in secrets if secret)
        self.events = []
        self.error_log = ''

    def inspect(self, source, backend, action, **args):
        policy = self.policies.get(source, TransmissionPolicy())
        try:
            if policy.mode == 'blocked':
                raise TransmissionBlocked('이 저장소는 모델 전송이 차단되어 있습니다. 설정에서 전송 정책을 확인하세요.')
            result = self.export(backend, policy, action, args)
            check_value(result, self.secrets)
            self.events.append({'source': source, 'action': action, 'state': '허용'})
            return result
        except TransmissionBlocked:
            self.events.append({'source': source, 'action': action, 'state': '차단'})
            raise

    def export(self, backend, policy, action, args):
        if action=='write_context':
            data=backend.get()
            return {key:data[key] for key in ('id','full_name','archived','disabled','has_issues') if key in data}
        if action == 'references':
            if policy.mode != 'selected':
                raise TransmissionBlocked('참조 본문 검색에는 선택 경로 전송 허용이 필요합니다.')
            query = args.get('query', '')
            if not isinstance(query, str) or not re.fullmatch(r'[A-Za-z_]\w{0,79}', query):
                raise ValueError('참조 검색은 1~80자의 식별자만 지원합니다.')
            from change_analysis import plain_text, TEST_PATH
            data = backend.run('files', ref=args.get('ref', ''))
            paths = data.get('paths', []) if isinstance(data, dict) else data.splitlines() if isinstance(data, str) else data
            paths = [p for p in paths if isinstance(p, str) and policy.permits(p) and
                     PurePosixPath(p).suffix.lower() in ('.py','.js','.ts','.tsx','.jsx','.java','.go','.rb','.rs','.cs','.kt','.php','.yaml','.yml')]
            paths.sort(key=lambda p: (query.casefold() not in p.casefold(), not bool(TEST_PATH.search(p)), p))
            pattern = re.compile(r'(?<!\w)' + re.escape(query) + r'(?!\w)')
            matches = []
            for path in paths[:20]:
                value = self.read(backend, policy, path, args.get('ref', ''))
                check_value(value, self.secrets)
                for number, line in enumerate(plain_text(value).splitlines(), 1):
                    match = pattern.search(line)
                    if match:
                        start = max(0, match.start() - 80)
                        matches.append({'path': path, 'line': number, 'snippet': line[start:start+240]})
                        if len(matches) >= 60:
                            break
                if len(matches) >= 60:
                    break
            return {'query': query, 'matches': matches, 'candidate_files': len(paths),
                    'truncated': len(paths) > 20 or len(matches) >= 60 or (isinstance(data, dict) and data.get('truncated', False)),
                    'scope': '허용 코드 파일 중 이름 연관·테스트 우선 최대 20개 본문, 결과 최대 60개. 단어 경계 텍스트 검색이며 호출 그래프가 아닙니다.'}
        if action in ('error_input', 'error_log'):
            if policy.mode != 'selected' or not policy.allow_error_logs:
                raise TransmissionBlocked('오류 로그 전송이 차단되어 있습니다. 설정에서 오류 로그 전송을 별도로 허용하세요.')
            if action == 'error_input':
                text = self.error_log
                if not text:
                    raise TransmissionBlocked('오류 로그가 제공되지 않았습니다.')
            else:
                text = self.read(backend, policy, args.get('path', ''), args.get('ref', ''))
            return {'text': text, 'scope': '사용자가 제공한 오류 증거. 원인 확정·재현 실행은 하지 않음.'}
        if action in ('pr_details', 'pr_files', 'pr_discussion', 'pr_snapshot', 'ci_run', 'ci_jobs', 'ci_logs', 'ci_snapshot'):
            from investigations import inspect_github
            if action == 'pr_details' and (policy.mode != 'selected' or not policy.allow_issue_text):
                raise TransmissionBlocked('PR 제목·본문 전송 허용이 필요합니다.')
            if action == 'pr_discussion' and (policy.mode != 'selected' or not policy.allow_review_text):
                raise TransmissionBlocked('PR 리뷰·댓글 전송을 별도로 허용하세요.')
            if action in ('ci_jobs', 'ci_logs') and (policy.mode != 'selected' or not policy.allow_ci_logs):
                raise TransmissionBlocked('CI 작업 정보·로그 전송을 별도로 허용하세요.')
            if action == 'pr_files' and (policy.mode != 'selected' or not policy.allow_diffs):
                raise TransmissionBlocked('PR diff 전송과 허용 경로 설정이 필요합니다.')
            data = inspect_github(backend, action, **args)
            if action == 'pr_files':
                files = [row for row in data['files'] if policy.permits(row.get('filename', '')) and
                         (not row.get('previous_filename') or policy.permits(row['previous_filename']))]
                data['excluded_files'] = len(data['files']) - len(files)
                data['files'] = [{k: row[k] for k in ('filename', 'previous_filename', 'status', 'patch') if k in row} for row in files]
                if not any(row.get('patch') for row in data['files']):
                    raise TransmissionBlocked('허용 범위에 분석 가능한 PR 텍스트 diff가 없습니다.')
            elif action == 'pr_discussion':
                data['inline'] = [row for row in data['inline'] if policy.permits(row.get('path', ''))]
            elif action == 'ci_jobs':
                for job in data['jobs']:
                    job['steps'] = [{k: step[k] for k in ('name', 'number', 'status', 'conclusion') if k in step} for step in job.get('steps', [])]
            elif action == 'ci_logs':
                # Scan the complete bounded log before selecting its tail for the model.
                check_value(data, self.secrets)
                length = len(data['text'])
                data['text'] = data['text'][-16000:]
                data['scope'] = f'로그 전체 비밀정보 검사 후 말미 최대 16000자 전송. 전체 길이 {length}자.'
            return data
        if action == 'context':
            data = backend.run(action, **args)
            data = {k: data[k] for k in ('branch', 'default_branch', 'ref', 'sha', 'file_scope') if k in data}
            data['target'] = 'local' if hasattr(backend, 'root') else getattr(backend, 'repo', 'github')
            return data
        if action == 'commits':
            data = backend.run(action, **args)
            if isinstance(data, str):
                return [{'sha': m[1], 'date': m[2]} for line in data.splitlines()
                        if (m := re.match(r'^([a-f0-9]{40,64})\s*\|\s*([^|]+)\|', line))]
            return [{k: row[k] for k in ('sha', 'date', 'url') if k in row} for row in data]
        if action in ('files', 'search'):
            data = backend.run('files', ref=args.get('ref', ''))
            paths = data.get('paths', []) if isinstance(data, dict) else data.splitlines() if isinstance(data, str) else data
            paths = [p for p in paths if isinstance(p, str) and policy.permits(p, content=policy.mode == 'selected')]
            if action == 'files':
                query = args.get('query', '').casefold()
                return {'paths': [p for p in paths if query in p.casefold()][:300],
                        'truncated': len(paths) > 300 or (isinstance(data, dict) and data.get('truncated', False)),
                        'scope': '전송 정책으로 필터링한 파일명 목록. 제외된 파일은 미조회.'}
            if hasattr(backend, 'repo') and not hasattr(backend, 'root'):
                return {'paths': [p for p in paths if args.get('query', '').casefold() in p.casefold()][:300],
                        'scope': 'GitHub은 정책으로 필터링한 파일명만 검색. 본문은 read로 별도 조회.'}
            if policy.mode != 'selected':
                raise TransmissionBlocked('파일 내용 검색은 선택 경로 전송을 허용한 경우에만 가능합니다.')
            query = args.get('query', '')
            if not query:
                raise ValueError('검색어가 필요합니다')
            hits = []
            for path in paths[:200]:
                text = self.read(backend, policy, path, args.get('ref', ''))
                check_value(text, self.secrets)
                text = text.get('text', '') if isinstance(text, dict) else text
                hits.extend(f'{path}:{line}' for line in text.splitlines() if query.casefold() in line.casefold())
                if len(hits) >= 60:
                    break
            return {'hits': hits[:60], 'scope': '허용 파일 최대 200개·결과 최대 60개. 제외된 경로는 검색하지 않았습니다.'}
        if action == 'read':
            return self.read(backend, policy, args.get('path', ''), args.get('ref', ''))
        if action == 'commit':
            if policy.mode != 'selected' or not policy.allow_diffs:
                raise TransmissionBlocked('커밋 diff 전송이 차단되어 있습니다. 허용 경로와 diff 전송 옵션을 설정하세요.')
            data = backend.export_commit(policy, args.get('ref', ''))
            files, excluded = [], data.get('excluded_files', 0)
            for row in data.get('files', []):
                if not policy.permits(row.get('filename', '')) or (row.get('previous_filename') and not policy.permits(row['previous_filename'])):
                    excluded += 1
                    continue
                files.append({k: row[k] for k in ('filename', 'previous_filename', 'status', 'patch') if k in row})
            if not any(row.get('patch') for row in files):
                raise TransmissionBlocked('허용 범위에서 전송 가능한 텍스트 diff가 없습니다. 제외된 파일·바이너리·누락 patch는 분석하지 않았습니다.')
            return {'sha': data.get('sha'), 'files': files,
                    'scope': f'허용 경로의 diff만 조회. 제외 파일 {excluded}개. ' + data.get('scope', '')}
        if action == 'status':
            return backend.export_status(policy)
        if action in ('issues', 'pulls'):
            data = backend.run(action, **args)
            fields = ('number', 'state', 'url', 'title', 'body') if policy.mode == 'selected' and policy.allow_issue_text else ('number', 'state', 'url')
            return [{k: row[k] for k in fields if k in row} for row in data]
        if action == 'branches':
            data = backend.export_branches()
            return [{k: row[k] for k in ('name', 'sha') if k in row} for row in data]
        raise TransmissionBlocked('전송 정책이 정의되지 않은 도구는 실행할 수 없습니다.')

    @staticmethod
    def read(backend, policy, path, ref):
        policy.require(path)
        result = backend.export_read(policy, path, ref)
        return result
