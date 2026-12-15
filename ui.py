"""Loopback-only web UI. Credentials and conversations live in process memory."""
import json
import copy
import hashlib
import os
from pathlib import Path
import secrets
import threading
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlsplit

from agent import ChatAgent, GitHubRepo, LocalRepo
from audit import AuditStore, DATA_DIR, repository_id, AuditError
from security import check_text, TransmissionBlocked
from errors import ServiceError

WEB = Path(__file__).with_name('web')


class Workspace:
    def __init__(self, demo=False, data_dir=None):
        self.audit = AuditStore(Path(data_dir or DATA_DIR) / 'audit.sqlite3')
        self.lock = threading.RLock()
        self.repos = {}
        self.messages = []
        self.agent = None
        self.busy = False
        self.progress = ''
        self.error = ''
        self.run = {}
        self.demo = demo
        self.api_key = os.environ.get('OPENAI_API_KEY', '')
        self.github_token = os.environ.get('GITHUB_TOKEN', '')
        self.model = os.environ.get('OPENAI_MODEL', 'gpt-4o-mini')
        self.approval_service = None
        self.action_context = ''

    def context_fingerprint(self):
        value={'repos':self.repos,'token':self.github_token,'api_key':self.api_key,'model':self.model,'demo':self.demo}
        return hashlib.sha256(json.dumps(value,sort_keys=True,ensure_ascii=False).encode()).hexdigest()

    def snapshot(self):
        with self.lock:
            return {'ui_version': 3, 'repos': list(self.repos.values()), 'messages': list(self.messages),
                    'busy': self.busy, 'progress': self.progress, 'error': self.error,
                    'run': copy.deepcopy(self.run), 'action':self.approval_service.view() if self.approval_service else None,
                    'settings': {'has_api_key': bool(self.api_key), 'has_github_token': bool(self.github_token),
                                 'model': self.model, 'demo': self.demo}, 'cwd': str(Path.cwd())}

    def reset(self):
        if self.approval_service:
            self.approval_service.cancel()
            self.sync_action_run(self.approval_service)
        self.approval_service = None
        self.agent = None
        self.messages = []
        self.error = self.progress = ''
        self.run = {}

    def mutate(self, route, data):
        with self.lock:
            if self.busy:
                raise ValueError('답변을 생성하는 동안에는 설정과 저장소를 변경할 수 없습니다')
            if route in ('/api/actions/approve','/api/actions/cancel','/api/actions/verify'):
                service=self.approval_service
                if not service or set(data)-{'id','digest'} or data.get('id')!=service.proposal['id'] or data.get('digest')!=service.proposal['digest']:
                    raise ValueError('현재 표시된 처리안의 버튼을 사용하세요')
                if self.context_fingerprint()!=self.action_context:
                    service.cancel()
                    self.sync_action_run(service)
                    raise ValueError('저장소·설정이 변경됐습니다. 처리안을 다시 준비하세요')
                if route.endswith('/cancel'):
                    if service.proposal['state']!='prepared':
                        raise ValueError('이미 처리 중이거나 종료된 작업입니다')
                    service.cancel()
                    self.sync_action_run(service)
                    self.messages.append({'role':'assistant','text':service.proposal['result']})
                    if self.agent:
                        self.agent.history.append({'role':'assistant','content':service.proposal['result']})
                        self.agent.history=self.agent.history[-8:]
                else:
                    verify=route.endswith('/verify')
                    if verify and service.proposal['state'] not in ('submitted','unknown','partial'):
                        raise ValueError('결과 재확인 대상이 아닙니다')
                    if not verify:
                        try:
                            service.claim(data.get('id'),data.get('digest'))
                        except ValueError:
                            if service.proposal['state']=='cancelled':
                                self.sync_action_run(service)
                            raise
                    self.busy=True
                    self.progress='GitHub 결과를 다시 조회하는 중…' if verify else '승인한 처리안을 반영하고 확인하는 중…'
                    try:
                        threading.Thread(target=self.apply_action,args=(service,verify),daemon=True).start()
                    except RuntimeError:
                        self.busy=False
                        self.progress=''
                        if not verify:
                            service.proposal.update(state='failed',result='실행 작업을 시작하지 못했습니다. GitHub 변경 없음.')
                            self.audit.action_update(service.proposal['id'],'failed','worker_start_failed')
                            self.sync_action_run(service)
                        raise ValueError('작업을 시작할 수 없습니다. 서버 상태를 확인하세요.') from None
            elif route == '/api/settings':
                model = data.get('model', self.model)
                if not isinstance(model, str) or not model.strip() or len(model) > 100:
                    raise ValueError('모델 이름을 입력하세요')
                for field in ('api_key', 'github_token'):
                    value = data.get(field, '')
                    if not isinstance(value, str) or len(value) > 1000:
                        raise ValueError('키 형식이 올바르지 않습니다')
                for field in ('api_key', 'github_token'):
                    value = data.get(field, '')
                    if data.get('clear_' + field):
                        setattr(self, field, '')
                    elif value.strip():
                        setattr(self, field, value.strip())
                self.model = model.strip()
                self.demo = bool(data.get('demo', self.demo))
                self.reset()
            elif route == '/api/repos':
                kind, target = data.get('kind'), data.get('target', '')
                if not isinstance(target, str) or not target.strip() or len(target) > 2000:
                    raise ValueError('폴더 경로 또는 저장소 URL을 입력하세요')
                if kind == 'local':
                    target = str(LocalRepo(target.strip()).root)
                    label = Path(target).name
                elif kind == 'github':
                    target = GitHubRepo(target.strip()).repo
                    label = target.split('/')[-1]
                else:
                    raise ValueError('저장소 종류가 올바르지 않습니다')
                for repo in self.repos.values():
                    if repo['kind'] == kind and repo['target'] == target:
                        raise ValueError('이미 목록에 추가된 저장소입니다')
                for repo in self.repos.values():
                    if repo['kind'] == kind:
                        repo['selected'] = False
                repo_id = secrets.token_hex(6)
                policy_id = repository_id(kind, target)
                self.repos[repo_id] = {'id': repo_id, 'kind': kind, 'target': target, 'label': label, 'selected': True,
                                       'policy_id': policy_id, 'policy': self.audit.policy(policy_id)}
                self.reset()
            elif route == '/api/policy':
                repo = self.repos.get(data.get('id'))
                if repo is None:
                    raise ValueError('저장소를 찾을 수 없습니다')
                policy = data.get('policy')
                check_text(json.dumps(policy, ensure_ascii=False), (self.api_key, self.github_token))
                repo['policy'] = self.audit.save_policy(repo['policy_id'], policy)
                self.reset()
            elif route in ('/api/select', '/api/remove'):
                repo = self.repos.get(data.get('id'))
                if repo is None:
                    raise ValueError('저장소를 찾을 수 없습니다')
                if route == '/api/remove':
                    del self.repos[repo['id']]
                else:
                    selected = not repo['selected']
                    for item in self.repos.values():
                        if item['kind'] == repo['kind']:
                            item['selected'] = False
                    repo['selected'] = selected
                self.reset()
            elif route == '/api/reset':
                self.reset()
            elif route == '/api/chat':
                if self.approval_service and self.approval_service.proposal['state']=='prepared':
                    raise ValueError('현재 처리안을 승인하거나 취소한 뒤 새 질문을 보내세요')
                question = data.get('question', '')
                if not isinstance(question, str) or not question.strip() or len(question) > 12000:
                    raise ValueError('질문을 1~12000자로 입력하세요')
                error_log = data.get('error_log', '')
                if not isinstance(error_log, str) or len(error_log) > 32000:
                    raise ValueError('오류 로그는 32000자 이하로 입력하세요')
                if self.agent is None:
                    selected = {r['kind']: r['target'] for r in self.repos.values() if r['selected']}
                    policies = {r['kind']: r['policy'] for r in self.repos.values() if r['selected']}
                    self.agent = ChatAgent(local='' if self.demo else selected.get('local', ''),
                                           github='' if self.demo else selected.get('github', ''),
                                           api_key=self.api_key, github_token=self.github_token,
                                           model=self.model, demo=self.demo, policies=policies, audit_store=self.audit)
                self.approval_service=None
                self.messages.append({'role': 'user', 'text': question.strip()})
                self.busy, self.error = True, ''
                self.run = {}
                self.progress = '연결한 저장소를 확인하는 중…'
                threading.Thread(target=self.answer, args=(question.strip(), error_log), daemon=True).start()
            else:
                raise ValueError('지원하지 않는 요청입니다')
            return self.snapshot()

    def answer(self, question, error_log=''):
        def progress(text):
            with self.lock:
                self.progress = text
                if isinstance(getattr(self.agent, 'last_run', None), dict):
                    self.run = copy.deepcopy(self.agent.last_run)
        try:
            result = self.agent.ask(question, progress, error_log=error_log) if error_log else self.agent.ask(question, progress)
            with self.lock:
                self.messages.append({'role': 'assistant', 'text': result})
                service=getattr(self.agent,'write_service',None)
                if service and self.agent.last_run.get('action_id')==service.proposal['id'] and self.agent.last_run.get('state')=='승인 대기':
                    self.approval_service=service
                    self.action_context=self.context_fingerprint()
        except Exception as exc:
            with self.lock:
                self.error = str(exc)
                self.messages.append({'role': 'error', 'text': str(exc)})
        finally:
            with self.lock:
                self.busy, self.progress = False, ''
                if isinstance(getattr(self.agent, 'last_run', None), dict):
                    self.run = copy.deepcopy(self.agent.last_run)

    def apply_action(self, service, verify=False):
        try:
            result=service.verify() if verify else service.execute()
            text=result['result']
            if result.get('url'):
                text+='\n\n[GitHub 결과 확인]('+result['url']+')'
            if result.get('demo'):
                text='데모 · 실제 GitHub 변경 없음\n'+text
            with self.lock:
                self.sync_action_run(service)
                self.messages.append({'role':'assistant','text':text})
                if self.agent:
                    self.agent.history.append({'role':'assistant','content':text})
                    self.agent.history=self.agent.history[-8:]
                self.error='' if result['state'] in ('completed','submitted') else result['result']
        except Exception as exc:
            with self.lock:
                self.error=str(exc) if isinstance(exc,(ValueError,ServiceError,AuditError)) else '처리 결과를 확인할 수 없습니다. GitHub에서 직접 확인하세요.'
                self.messages.append({'role':'error','text':self.error})
        finally:
            with self.lock:
                self.busy=False
                self.progress=''

    def sync_action_run(self, service):
        labels={'prepared':'승인 대기','executing':'반영 중','completed':'반영 확인','submitted':'확인 대기',
                'partial':'부분 반영','unknown':'결과 불명','failed':'보류','cancelled':'취소'}
        self.run.update(state=labels[service.proposal['state']],action_id=service.proposal['id'])
        self.run.setdefault('runbook',service.proposal['kind'])
        self.audit.update(service.run_id,self.run,(self.api_key,self.github_token),final=True)


def make_server(port=8765, demo=False, data_dir=None):
    workspace = Workspace(demo, data_dir)
    csrf = secrets.token_urlsafe(32)

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass  # Never log questions or credentials.

        def respond(self, status, body, content_type='application/json; charset=utf-8'):
            if not isinstance(body, bytes):
                body = json.dumps(body, ensure_ascii=False).encode()
            self.send_response(status)
            self.send_header('Content-Type', content_type)
            self.send_header('Content-Length', str(len(body)))
            self.send_header('Cache-Control', 'no-store')
            self.send_header('X-Content-Type-Options', 'nosniff')
            self.send_header('Referrer-Policy', 'no-referrer')
            self.send_header('Content-Security-Policy', "default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data:; connect-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'self'")
            self.end_headers()
            try:
                self.wfile.write(body)
            except (BrokenPipeError, ConnectionResetError):
                pass

        def trusted_host(self):
            # Explicit loopback Host checks also prevent DNS rebinding.
            return self.headers.get('Host') in (f'127.0.0.1:{self.server.server_port}', f'localhost:{self.server.server_port}')

        def authorized(self):
            if not self.trusted_host() or self.headers.get('X-Session-Token') != csrf:
                return False
            origin = self.headers.get('Origin')
            return origin is None or origin in (f'http://127.0.0.1:{self.server.server_port}', f'http://localhost:{self.server.server_port}')

        def do_GET(self):
            if not self.trusted_host():
                self.respond(403, {'error': '허용되지 않은 호스트'})
                return
            path = urlsplit(self.path).path
            if path.startswith('/api/'):
                if not self.authorized():
                    self.respond(403, {'error': '페이지를 새로고침하세요'})
                else:
                    try:
                        if path == '/api/state':
                            result = workspace.snapshot()
                        elif path == '/api/runs':
                            result = {'runs': workspace.audit.list_runs()}
                        elif path.startswith('/api/runs/') and len(path.rsplit('/', 1)[-1]) == 36:
                            result = workspace.audit.read_run(path.rsplit('/', 1)[-1])
                        else:
                            self.respond(404, {'error': '찾을 수 없습니다'})
                            return
                        self.respond(200, result)
                    except ValueError:
                        self.respond(404, {'error': '기록을 찾을 수 없습니다'})
                    except AuditError as exc:
                        self.respond(503, {'error': str(exc)})
            elif path in ('/', '/app.js', '/style.css'):
                filename = {'/': 'index.html', '/app.js': 'app.js', '/style.css': 'style.css'}[path]
                body = (WEB / filename).read_bytes()
                if path == '/':
                    body = body.replace(b'__SESSION_TOKEN__', csrf.encode())
                content_type = {'/': 'text/html; charset=utf-8', '/app.js': 'text/javascript; charset=utf-8', '/style.css': 'text/css; charset=utf-8'}[path]
                self.respond(200, body, content_type)
            else:
                self.respond(404, {'error': '찾을 수 없습니다'})

        def do_POST(self):
            if not self.authorized():
                self.respond(403, {'error': '허용되지 않은 요청입니다. 페이지를 새로고침하세요'})
                return
            try:
                size = int(self.headers.get('Content-Length', '0'))
                if not 0 < size <= 160000 or self.headers.get_content_type() != 'application/json':
                    raise ValueError('올바른 JSON 요청이 필요합니다')
                data = json.loads(self.rfile.read(size))
                if not isinstance(data, dict):
                    raise ValueError('요청 형식이 올바르지 않습니다')
                self.respond(200, workspace.mutate(self.path, data))
            except ServiceError as exc:
                self.respond(502, {'error': str(exc), 'error_code': exc.code})
            except (ValueError, TypeError, TransmissionBlocked) as exc:
                self.respond(400, {'error': str(exc)})
            except Exception:
                self.respond(500, {'error': '요청 처리에 실패했습니다. 저장소 접근과 서버 실행 상태를 확인하세요'})

    server = ThreadingHTTPServer(('127.0.0.1', port), Handler)
    server.daemon_threads = True
    server.workspace = workspace
    return server


def launch(demo=False, port=8765, open_browser=True, data_dir=None):
    try:
        server = make_server(port, demo, data_dir)
    except OSError as exc:
        raise SystemExit(f'서버를 시작할 수 없습니다: {exc}\n다른 포트로 실행하세요: python agent.py --port 8766') from None
    url = f'http://127.0.0.1:{server.server_port}'
    print(f'저장소 채팅: {url}\n종료: Ctrl+C', flush=True)
    if open_browser:
        webbrowser.open(url)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
