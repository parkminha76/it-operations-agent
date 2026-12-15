"""Allowlisted GitHub writes. Planning only reads; execution requires a UI approval claim."""
import copy
from datetime import datetime, timezone, timedelta
import hashlib
import json
import re
import time
import threading
import urllib.parse
import uuid

from audit import AuditError
from errors import ServiceError
from security import check_value

BOOKS = {'github_issue_create','github_issue_update','github_pr_comment','github_ci_rerun'}
NAMES = {'github_issue_create':'이슈 생성', 'github_issue_update':'이슈 라벨·담당자 추가',
         'github_pr_comment':'PR 리뷰 의견 등록', 'github_ci_rerun':'CI 재실행'}
SCHEMA = {'type':'object','properties':{
    'title':{'type':'string'},'body':{'type':'string'},
    'labels':{'type':'array','items':{'type':'string'}},'assignees':{'type':'array','items':{'type':'string'}},
    'issue_number':{'type':'integer'},'failed_only':{'type':'boolean'}},
    'required':['title','body','labels','assignees','issue_number','failed_only'],'additionalProperties':False}


def number(value):
    if type(value) is not int or value <= 0:
        raise ValueError('대상 번호 또는 실행 ID가 필요합니다')
    return value


def validate(kind, plan):
    raw = plan.get('write_params') or {}
    if not isinstance(raw,dict) or set(raw)-set(SCHEMA['properties']):
        raise ValueError('허용되지 않은 처리안 형식입니다')
    params = {'title':'','body':'','labels':[],'assignees':[],'issue_number':0,'failed_only':True, **raw}
    for field, limit in (('title',256),('body',10000)):
        if not isinstance(params[field],str) or len(params[field])>limit:
            raise ValueError('제목은 256자, 본문은 10000자 이하여야 합니다')
        params[field] = params[field].strip()
    if re.search(r'[\x00-\x1f]',params['title']) or '\0' in params['body']:
        raise ValueError('제목의 제어 문자와 본문의 NUL 문자는 사용할 수 없습니다')
    for field in ('labels','assignees'):
        values = params[field]
        if not isinstance(values,list) or len(values)>10 or any(not isinstance(v,str) or not v.strip() or len(v)>50 or re.search(r'[\x00-\x1f]',v) for v in values):
            raise ValueError('라벨·담당자는 이름을 최대 10개까지 지정하세요')
        params[field] = list(dict.fromkeys(v.strip() for v in values))
    if any(not re.fullmatch(r'[A-Za-z0-9](?:[A-Za-z0-9-]{0,37}[A-Za-z0-9])?',v) for v in params['assignees']):
        raise ValueError('담당자는 GitHub 사용자 로그인 이름으로 지정하세요')
    if kind=='github_issue_create' and not params['title']:
        raise ValueError('생성할 이슈 제목과 필요한 본문을 알려주세요')
    if kind=='github_issue_update':
        number(params['issue_number'])
        if not params['labels'] and not params['assignees']:
            raise ValueError('추가할 라벨 또는 담당자를 알려주세요. 기존 값을 제거하거나 덮어쓰지는 않습니다.')
    if kind=='github_pr_comment':
        params['pr_number'] = number(plan.get('pr_number'))
        if not params['body']:
            raise ValueError('등록할 리뷰 의견 내용 또는 앞선 검토 결과를 사용할지 알려주세요')
    if kind=='github_ci_rerun':
        params['run_id'] = number(plan.get('run_id'))
        if type(params['failed_only']) is not bool:
            raise ValueError('실패 작업만 재실행할지 전체를 재실행할지 지정하세요')
    return params


def target_question(runner, params):
    """A model cannot invent the numeric target of a write proposal."""
    kind=runner.record['runbook']
    if runner.agent.demo or kind=='github_issue_create':
        return ''
    field, prefix, resource = ('issue_number',r'(?:이슈|issue)\s*#?\s*','issues') if kind=='github_issue_update' else (
        ('pr_number',r'(?:\bPR|pull\s*request|풀\s*리퀘스트)\s*#?\s*','pull') if kind=='github_pr_comment' else
        ('run_id',r'(?:실행\s*(?:ID\s*)?|\brun\s*(?:ID\s*)?|\bCI\s*#\s*)','actions/runs'))
    repository=runner.sources['github'].repo
    urls=re.findall(r'https://github\.com/([\w.-]+/[\w.-]+)/'+resource+r'/(\d+)',runner.question,re.I)
    if any(repo.casefold()!=repository.casefold() for repo,_ in urls):
        return '질문의 GitHub 대상과 선택한 저장소가 다릅니다. 올바른 저장소를 선택해 주세요.'
    def numbers(text):
        values={int(value) for value in re.findall(prefix+r'(\d+)(?!\d)',text,re.I)}
        values.update(int(value) for value in re.findall(r'#(\d+)(?!\d)',text))
        values.update(int(value) for repo,value in re.findall(r'https://github\.com/([\w.-]+/[\w.-]+)/'+resource+r'/(\d+)',text,re.I)
                      if repo.casefold()==repository.casefold())
        return values
    current=numbers(runner.question)
    prior=set()
    for row in runner.agent.history:
        if row['role']=='user':
            prior.update(numbers(row['content']))
        else:
            prior.update(int(value) for repo,value in re.findall(r'https://github\.com/([\w.-]+/[\w.-]+)/'+resource+r'/(\d+)',row['content'],re.I)
                         if repo.casefold()==repository.casefold())
    if params[field] not in (current or prior):
        return '반영할 대상 번호를 명시해 주세요. 이슈 번호·PR 번호·CI 실행 ID를 임의로 정하지 않습니다.'
    return ''


class WriteService:
    def __init__(self, repo, audit, secrets=(), demo=False):
        self.repo, self.audit, self.secrets, self.demo = repo, audit, secrets, demo
        self.proposal = None
        self.remote = {}
        self.execution_lock = threading.Lock()
        self.started = False

    def snapshot(self, kind, params):
        repo = self.repo.get()
        if repo.get('full_name','').casefold()!=self.repo.repo.casefold() or repo.get('archived') or repo.get('disabled'):
            raise ValueError('저장소 주소 변경·보관·비활성 상태를 확인하고 처리안을 다시 만드세요')
        result = {'repository_id':number(repo.get('id'))}
        if kind.startswith('github_issue'):
            if not repo.get('has_issues',True):
                raise ValueError('이 저장소는 이슈 기능을 사용하지 않습니다')
            for label in params['labels']:
                self.repo.get('/labels/'+urllib.parse.quote(label,safe=''))
            for user in params['assignees']:
                self.repo.get('/assignees/'+urllib.parse.quote(user,safe=''))
            if kind=='github_issue_update':
                issue = self.repo.get('/issues/'+str(params['issue_number']))
                if issue.get('pull_request'):
                    raise ValueError('이슈 번호가 아닌 PR 번호입니다. 이 작업은 이슈에만 적용합니다.')
                result.update(target_id=number(issue['id']),updated_at=issue['updated_at'],state=issue['state'])
        elif kind=='github_pr_comment':
            pr = self.repo.get('/pulls/'+str(params['pr_number']))
            if pr['state']!='open':
                raise ValueError('열린 PR에만 리뷰 의견을 등록합니다')
            if not isinstance(pr['head']['sha'],str) or not re.fullmatch(r'[0-9a-fA-F]{40}',pr['head']['sha']):
                raise ValueError('PR 기준 커밋을 확인하지 못했습니다')
            result.update(target_id=number(pr['id']),head_sha=pr['head']['sha'])
        elif kind=='github_ci_rerun':
            run = self.repo.get('/actions/runs/'+str(params['run_id']))
            try:
                created = datetime.fromisoformat(run['created_at'].replace('Z','+00:00'))
                if created.tzinfo is None or created.utcoffset() is None:
                    raise ValueError()
            except (KeyError, TypeError, ValueError, AttributeError):
                raise ValueError('CI 최초 실행 시각을 확인하지 못했습니다. 재실행 가능 기간을 확인한 뒤 다시 요청하세요.') from None
            age = datetime.now(timezone.utc)-created
            if age < timedelta(0):
                raise ValueError('CI 최초 실행 시각이 미래입니다. 서버 시각과 GitHub 실행 정보를 확인하세요.')
            if age >= timedelta(days=30):
                raise ValueError('CI 최초 실행 후 30일이 지나 재실행할 수 없습니다. GitHub에서 새 실행을 시작한 뒤 새 실행 ID로 요청하세요.')
            if run['status']!='completed':
                raise ValueError('완료된 CI 실행만 재실행할 수 있습니다')
            if not isinstance(run['head_sha'],str) or not re.fullmatch(r'[0-9a-fA-F]{40}',run['head_sha']):
                raise ValueError('CI 기준 커밋을 확인하지 못했습니다')
            if params['failed_only'] and run.get('conclusion') not in ('failure','timed_out'):
                raise ValueError('실패 작업 재실행은 실패·시간 초과 실행에만 적용합니다')
            result.update(target_id=number(run['id']),head_sha=run['head_sha'],attempt=number(run['run_attempt']))
        return result

    def prepare(self, kind, params, run_id):
        if kind not in BOOKS:
            raise ValueError('지원하지 않는 쓰기 작업입니다')
        if not self.demo and not self.repo.token:
            raise ValueError('GitHub 쓰기 처리안에는 설정의 GitHub 토큰이 필요합니다')
        check_value(params,self.secrets)
        baseline = self.snapshot(kind,params)
        frozen = {'kind':kind,'repository':self.repo.repo,'params':copy.deepcopy(params),'baseline':baseline,'demo':self.demo}
        digest = hashlib.sha256(json.dumps(frozen,sort_keys=True,ensure_ascii=False).encode()).hexdigest()
        identifier = str(uuid.uuid4())
        self.run_id=run_id
        self.proposal = {**frozen,'id':identifier,'digest':digest,'state':'prepared','name':NAMES[kind],
                         'expires_at':(datetime.now(timezone.utc)+timedelta(minutes=15)).isoformat(),
                         'demo':self.demo,'result':'승인 전에는 GitHub를 변경하지 않습니다.'}
        self.deadline = time.monotonic()+900
        self.audit.action_begin(identifier,run_id,kind,self.repo.repo,digest,
                                {'target':params.get('issue_number') or params.get('pr_number') or params.get('run_id') or 0,
                                 'labels_count':len(params['labels']),'assignees_count':len(params['assignees']),
                                 'head_sha':baseline.get('head_sha',''),'attempt':baseline.get('attempt',0)})
        return self.view()

    def view(self):
        return copy.deepcopy(dict(self.proposal)) if self.proposal else None

    def check_digest(self):
        p=self.proposal
        value={key:p[key] for key in ('kind','repository','params','baseline','demo')}
        digest=hashlib.sha256(json.dumps(value,sort_keys=True,ensure_ascii=False).encode()).hexdigest()
        if digest!=p['digest'] or p['demo']!=self.demo or p['repository']!=self.repo.repo:
            raise ValueError('승인할 처리안 내용이 변경됐습니다. 다시 준비하세요')

    def cancel(self):
        if self.proposal and self.proposal['state']=='prepared':
            self.audit.action_update(self.proposal['id'],'cancelled','cancel')
            self.proposal.update(state='cancelled',result='처리안을 취소했습니다. GitHub 변경 없음.')

    def claim(self, identifier, digest):
        p = self.proposal
        if not p or p['id']!=identifier or p['digest']!=digest or p['state']!='prepared':
            raise ValueError('현재 표시된 처리안만 한 번 승인할 수 있습니다')
        if time.monotonic()>self.deadline:
            self.cancel()
            raise ValueError('처리안이 만료됐습니다. 최신 상태로 다시 요청하세요')
        self.check_digest()
        self.audit.action_claim(identifier,digest)
        p['state']='executing'

    def post(self, path, body):
        # This is the only network mutation boundary. No automatic retry.
        from agent import api
        if self.demo:
            return self.repo.post(path,body)
        return api('https://api.github.com/repos/'+self.repo.repo+path,self.repo.token,body)

    def execute(self):
        p = self.proposal
        with self.execution_lock:
            if self.started or p['state']!='executing' or self.audit.action_read(p['id'])['state']!='executing':
                raise ValueError('실행 승인 상태가 아니거나 이미 실행한 처리안입니다')
            self.started=True
        kind, params = p['kind'], p['params']
        sent = False
        responses = 0
        try:
            self.check_digest()
            if self.snapshot(kind,params)!=p['baseline']:
                raise ValueError('승인 대기 중 대상이 변경됐습니다. 최신 상태로 처리안을 다시 만드세요')
            if time.monotonic()>self.deadline:
                raise ValueError('대상 확인 중 처리안이 만료됐습니다. 다시 준비하세요')
            operations = []
            if kind=='github_issue_create':
                operations=[('/issues',{k:params[k] for k in ('title','body','labels','assignees')})]
            elif kind=='github_issue_update':
                base='/issues/'+str(params['issue_number'])
                operations=[(base+'/'+field,{field:params[field]}) for field in ('labels','assignees') if params[field]]
            elif kind=='github_pr_comment':
                operations=[('/pulls/'+str(params['pr_number'])+'/reviews',{'body':params['body'],'event':'COMMENT','commit_id':p['baseline']['head_sha']})]
            elif kind=='github_ci_rerun':
                operations=[('/actions/runs/'+str(params['run_id'])+('/rerun-failed-jobs' if params['failed_only'] else '/rerun'),{})]
            for index,(path,body) in enumerate(operations):
                self.audit.action_update(p['id'],'executing',f'write_intent_{index+1}')
                sent=True
                result = self.post(path,body)
                responses+=1
                if kind=='github_issue_create':
                    self.remote['number']=number(result.get('number'))
                elif kind=='github_pr_comment':
                    self.remote['review_id']=number(result.get('id'))
                self.audit.action_update(p['id'],'executing',f'write_response_{index+1}',self.remote.get('number') or self.remote.get('review_id') or 0)
            self.verify()
        except Exception as exc:
            state='partial' if responses else 'unknown' if sent else 'failed'
            detail = str(exc) if isinstance(exc,(ServiceError,ValueError,AuditError)) else '요청 처리 오류'
            p.update(state=state,result=('일부 반영됐거나 결과 확인이 필요합니다. 자동 재시도하지 않습니다. ' if sent else 'GitHub 쓰기를 시작하지 않았습니다. ')+detail)
            try:
                self.audit.action_update(p['id'],state,'execution_stopped')
            except AuditError:
                p['result']+=' 실행 기록 저장에도 실패했습니다. GitHub에서 결과를 직접 확인하세요.'
        return self.view()

    def verify(self):
        p, params = self.proposal, self.proposal['params']
        if p['state'] not in ('executing','submitted','unknown','partial'):
            raise ValueError('결과 재확인 대상이 아닙니다')
        kind=p['kind']
        complete=False
        if kind.startswith('github_issue'):
            target=self.remote.get('number') if kind=='github_issue_create' else params['issue_number']
            if not target:
                raise ValueError('응답을 받지 못해 생성 여부를 자동 확인할 수 없습니다. GitHub 이슈 목록을 직접 확인하세요.')
            issue=self.repo.get('/issues/'+str(target))
            complete=({x.casefold() for x in params['labels']}<={x['name'].casefold() for x in issue.get('labels',[])} and
                      {x.casefold() for x in params['assignees']}<={x['login'].casefold() for x in issue.get('assignees',[])})
            if kind=='github_issue_create':
                complete=complete and issue['title']==params['title'] and (issue.get('body') or '').replace('\r\n','\n')==params['body'].replace('\r\n','\n')
            else:
                complete=complete and issue['id']==p['baseline']['target_id']
            url=f'https://github.com/{self.repo.repo}/issues/{target}'
        elif kind=='github_pr_comment':
            review_id=self.remote.get('review_id')
            if not review_id:
                raise ValueError('리뷰 등록 응답이 없어 자동 확인할 수 없습니다. GitHub PR의 리뷰를 직접 확인하세요.')
            review=self.repo.get(f'/pulls/{params["pr_number"]}/reviews/{review_id}')
            pr=self.repo.get('/pulls/'+str(params['pr_number']))
            complete=(review.get('commit_id')==p['baseline']['head_sha'] and review.get('state')=='COMMENTED' and
                      (review.get('body') or '').replace('\r\n','\n')==params['body'].replace('\r\n','\n') and pr['head']['sha']==p['baseline']['head_sha'])
            url=f'https://github.com/{self.repo.repo}/pull/{params["pr_number"]}#pullrequestreview-{review_id}'
        else:
            run=self.repo.get('/actions/runs/'+str(params['run_id']))
            complete=run['head_sha']==p['baseline']['head_sha'] and run['run_attempt']>p['baseline']['attempt']
            url=f'https://github.com/{self.repo.repo}/actions/runs/{params["run_id"]}'
        state='completed' if complete else 'submitted' if kind=='github_ci_rerun' else 'partial'
        self.audit.action_update(p['id'],state,'verification',self.remote.get('number') or self.remote.get('review_id') or params.get('run_id',0))
        p.update(state=state,url=url,result=('반영을 조회로 확인했습니다.' if complete else
                 '요청은 접수됐지만 새 실행 시도는 아직 확인되지 않았습니다. 결과를 다시 확인하세요.' if state=='submitted' else
                 '일부 값이 승인 내용과 다르거나 PR 커밋이 변경됐습니다. GitHub 결과를 확인하세요.'))
        if kind=='github_ci_rerun' and complete:
            p['result']='새 CI 실행 시도를 확인했습니다. 실행 성공 여부는 별도로 확인해야 합니다.'
        return self.view()


class DemoWriteRepo:
    """In-memory simulation; never calls GitHub."""
    repo, token = 'demo/project', ''
    def __init__(self):
        self.issues={142:{'id':142,'number':142,'title':'데모 이슈','body':'','labels':[],'assignees':[],'updated_at':'initial','state':'open'}}
        self.reviews={}
        self.attempt=1
    def get(self,path='',**kwargs):
        if not path:
            return {'id':1,'full_name':self.repo,'archived':False,'has_issues':True}
        if path.startswith('/labels/') or path.startswith('/assignees/'):
            return {}
        if path.startswith('/issues/'):
            return copy.deepcopy(self.issues[number(int(path.split('/')[2]))])
        if '/reviews/' in path:
            return copy.deepcopy(self.reviews[int(path.rsplit('/',1)[1])])
        if path.startswith('/pulls/'):
            return {'id':42,'state':'open','head':{'sha':'a'*40}}
        if path.startswith('/actions/runs/'):
            return {'id':123,'head_sha':'a'*40,'run_attempt':self.attempt,'status':'completed','conclusion':'failure',
                    'created_at':(datetime.now(timezone.utc)-timedelta(days=1)).isoformat()}
        raise ValueError('지원하지 않는 데모 조회')
    def post(self,path,body):
        if path=='/issues':
            identifier=max(self.issues)+1
            self.issues[identifier]={'id':identifier,'number':identifier,'title':body['title'],'body':body['body'],
                'labels':[{'name':x} for x in body['labels']],'assignees':[{'login':x} for x in body['assignees']],
                'updated_at':'created','state':'open'}
            return {'number':identifier}
        if path.startswith('/issues/'):
            issue=self.issues[int(path.split('/')[2])]
            field=path.rsplit('/',1)[1]
            key='name' if field=='labels' else 'login'
            existing={row[key] for row in issue[field]}
            issue[field].extend({key:x} for x in body[field] if x not in existing)
            issue['updated_at']+='changed'
            return {}
        if path.endswith('/reviews'):
            identifier=len(self.reviews)+1
            self.reviews[identifier]={'id':identifier,'body':body['body'],'commit_id':body['commit_id'],'state':'COMMENTED'}
            return {'id':identifier}
        if path.startswith('/actions/runs/'):
            self.attempt+=1
            return {}
        raise ValueError('지원하지 않는 데모 쓰기')


def prepare_runbook(runner):
    from agent import GitHubRepo
    r=runner
    policy=r.agent.guard.policies.get('github')
    if not r.agent.demo and policy and policy.mode=='blocked':
        from security import TransmissionBlocked
        raise TransmissionBlocked('GitHub 저장소가 전송 차단 상태입니다. 정책을 확인하세요.')
    old=getattr(r.agent,'write_service',None)
    backend=(old.repo if old and isinstance(old.repo,DemoWriteRepo) else DemoWriteRepo()) if r.agent.demo else r.sources['github']
    if not r.agent.demo and not isinstance(backend,GitHubRepo):
        # Test doubles may supply the same get/token/repo interface.
        if not all(hasattr(backend,key) for key in ('get','token','repo')):
            raise ValueError('GitHub 저장소 연결이 필요합니다')
    service=WriteService(backend,r.agent.audit,r.agent.guard.secrets,r.agent.demo)
    proposal=service.prepare(r.record['runbook'],r.write_params,r.agent.run_id)
    r.agent.write_service=service
    r.record['action_id']=proposal['id']
    return ('GitHub 처리안을 준비했습니다. 아래 처리안에서 저장소·내용·범위를 확인한 뒤 승인해 주세요.\n'
            '승인 전에는 GitHub 변경 요청을 보내지 않습니다.' + ('\n데모: 승인해도 실제 GitHub에는 반영하지 않습니다.' if r.agent.demo else ''))
