import copy
import io
import json
import threading
import tempfile
import time
import unittest
from datetime import datetime, timezone, timedelta
from unittest.mock import patch

from agent import api, ChatAgent
from audit import AuditStore, AuditError
from errors import ServiceError
from security import TransmissionBlocked
from test_runbooks import Model, plan
from write_actions import WriteService, DemoWriteRepo, validate
from ui import Workspace


class Repo(DemoWriteRepo):
    token='fake-token'
    def __init__(self):
        super().__init__()
        self.posts=[]
        self.head='a'*40
    def get(self,path='',**kwargs):
        result=super().get(path,**kwargs)
        if path.startswith('/pulls/') and '/reviews/' not in path:
            result['head']['sha']=self.head
        return result
    def post(self,path,body):
        self.posts.append((path,copy.deepcopy(body)))
        return super().post(path,body)
    def run(self,action,**kwargs):
        if action=='context':
            return {'branch':'main','ref':'main','sha':self.head,'file_scope':'fixed'}
        raise AssertionError(action)


class WriteTests(unittest.TestCase):
    def setUp(self):
        self.store=AuditStore(':memory:')
        self.addCleanup(self.store.close)
        self.run_id=self.store.begin('test',{}, {},True)
        self.repo=Repo()

    def prepare(self,kind='github_issue_create',**raw):
        selection={'write_params':{'title':'Issue draft','body':'BODY_NOT_FOR_AUDIT',
                   'labels':['bug'],'assignees':['demo-user'],'issue_number':142,**raw},'pr_number':42,'run_id':123}
        service=WriteService(self.repo,self.store,('fake-token',),demo=True)
        service.prepare(kind,validate(kind,selection),self.run_id)
        return service

    def approve(self,service):
        service.claim(service.proposal['id'],service.proposal['digest'])
        return service.execute()

    def test_preview_sends_no_writes_and_audit_contains_no_draft(self):
        service=self.prepare()
        self.assertEqual(self.repo.posts,[])
        raw=json.dumps(self.store.action_read(service.proposal['id']))
        self.assertNotIn('BODY_NOT_FOR_AUDIT',raw)
        self.assertNotIn('demo-user',raw)
        self.assertNotIn('fake-token',raw)
        with self.assertRaises(ValueError):
            service.execute()
        self.assertEqual(self.repo.posts,[])

    def test_approved_create_is_verified_and_cannot_repeat(self):
        service=self.prepare()
        result=self.approve(service)
        self.assertEqual(result['state'],'completed')
        self.assertEqual(self.repo.posts[0][0],'/issues')
        self.assertEqual(self.repo.posts[0][1]['title'],'Issue draft')
        self.assertIn('/issues/143',result['url'])
        with self.assertRaises(ValueError):
            service.claim(result['id'],result['digest'])
        with self.assertRaises(ValueError):
            service.execute()
        self.assertEqual(len(self.repo.posts),1)

    def test_hash_id_and_payload_tampering_are_rejected(self):
        service=self.prepare()
        with self.assertRaises(ValueError):
            service.claim('wrong',service.proposal['digest'])
        with self.assertRaises(ValueError):
            service.claim(service.proposal['id'],'wrong')
        service.proposal['params']['body']='CHANGED AFTER PREVIEW'
        with self.assertRaises(ValueError):
            service.claim(service.proposal['id'],service.proposal['digest'])
        self.assertEqual(self.repo.posts,[])

    def test_tampering_after_approval_is_also_rejected(self):
        service=self.prepare()
        service.claim(service.proposal['id'],service.proposal['digest'])
        service.proposal['params']['labels']=['other']
        self.assertEqual(service.execute()['state'],'failed')
        self.assertEqual(self.repo.posts,[])

    def test_demo_mode_cannot_change_after_preview(self):
        service=self.prepare()
        service.proposal['demo']=False
        with self.assertRaises(ValueError): service.claim(service.proposal['id'],service.proposal['digest'])
        self.assertEqual(self.repo.posts,[])

    def test_cancel_expiry_and_persistent_replay_guard(self):
        service=self.prepare()
        service.cancel()
        with self.assertRaises(ValueError):
            service.claim(service.proposal['id'],service.proposal['digest'])
        expired=self.prepare()
        expired.deadline=0
        with self.assertRaises(ValueError):
            expired.claim(expired.proposal['id'],expired.proposal['digest'])
        service=self.prepare()
        replay=copy.deepcopy(service.proposal)
        self.approve(service)
        other=WriteService(self.repo,self.store,demo=True)
        other.proposal=replay
        other.deadline=service.deadline
        with self.assertRaises(ValueError):
            other.claim(replay['id'],replay['digest'])

    def test_changed_pr_or_ci_or_issue_stops_before_post(self):
        for kind in ('github_pr_comment','github_ci_rerun','github_issue_update'):
            with self.subTest(kind=kind):
                service=self.prepare(kind)
                if kind=='github_pr_comment': self.repo.head='b'*40
                if kind=='github_ci_rerun': self.repo.attempt+=1
                if kind=='github_issue_update': self.repo.issues[142]['updated_at']='changed outside app'
                before=len(self.repo.posts)
                self.assertEqual(self.approve(service)['state'],'failed')
                self.assertEqual(len(self.repo.posts),before)

    def test_additive_labels_and_assignees_preserve_existing_values(self):
        self.repo.issues[142]['labels']=[{'name':'existing'}]
        self.repo.issues[142]['assignees']=[{'login':'existing-user'}]
        service=self.prepare('github_issue_update')
        self.assertEqual(self.approve(service)['state'],'completed')
        self.assertEqual([x[0] for x in self.repo.posts],['/issues/142/labels','/issues/142/assignees'])
        issue=self.repo.issues[142]
        self.assertEqual({x['name'] for x in issue['labels']},{'bug','existing'})
        self.assertEqual({x['login'] for x in issue['assignees']},{'demo-user','existing-user'})

    def test_review_is_comment_only_and_pins_approved_head(self):
        service=self.prepare('github_pr_comment')
        self.assertEqual(self.approve(service)['state'],'completed')
        path,body=self.repo.posts[0]
        self.assertEqual(path,'/pulls/42/reviews')
        self.assertEqual(body,{'body':'BODY_NOT_FOR_AUDIT','event':'COMMENT','commit_id':'a'*40})

    def test_production_transport_posts_only_the_frozen_endpoint_and_body(self):
        service=WriteService(self.repo,self.store,demo=False)
        params=validate('github_issue_create',{'write_params':{'title':'Exact title','body':'Exact body'}})
        with patch('agent.api',side_effect=lambda url,token,body:self.repo.post(url.removeprefix('https://api.github.com/repos/demo/project'),body)) as send:
            service.prepare('github_issue_create',params,self.run_id)
            send.assert_not_called()
            result=self.approve(service)
        self.assertEqual(result['state'],'completed')
        send.assert_called_once_with('https://api.github.com/repos/demo/project/issues','fake-token',
                                     {'title':'Exact title','body':'Exact body','labels':[],'assignees':[]})

    def test_whole_workflow_rerun_uses_separate_approved_scope(self):
        service=self.prepare('github_ci_rerun',failed_only=False)
        self.assertEqual(self.approve(service)['state'],'completed')
        self.assertEqual(self.repo.posts[0][0],'/actions/runs/123/rerun')

    def test_ci_rerun_age_is_checked_at_prepare_and_again_before_post(self):
        original=self.repo.get
        clock=datetime(2026,12,15,tzinfo=timezone.utc)
        created=clock-timedelta(days=30)
        def get(path='',**kwargs):
            result=original(path,**kwargs)
            if path.startswith('/actions/runs/'):
                result['created_at']=created.isoformat()
            return result
        with patch.object(self.repo,'get',side_effect=get), patch('write_actions.datetime') as dates:
            dates.now.return_value=clock
            dates.fromisoformat.side_effect=datetime.fromisoformat
            for value in (clock-timedelta(days=30),clock-timedelta(days=31),clock+timedelta(seconds=1)):
                created=value
                with self.assertRaises(ValueError): self.prepare('github_ci_rerun')
            created=clock-timedelta(days=30)+timedelta(seconds=1)
            service=self.prepare('github_ci_rerun')
            dates.now.return_value=clock+timedelta(seconds=1)
            self.assertEqual(self.approve(service)['state'],'failed')
        self.assertEqual(self.repo.posts,[])

    def test_ci_rerun_rejects_missing_invalid_or_naive_created_time(self):
        original=self.repo.get
        for value in (None,'invalid','2026-12-14T00:00:00'):
            def get(path='',**kwargs):
                result=original(path,**kwargs)
                if path.startswith('/actions/runs/'): result['created_at']=value
                return result
            with self.subTest(value=value),patch.object(self.repo,'get',side_effect=get):
                with self.assertRaises(ValueError): self.prepare('github_ci_rerun')
        self.assertEqual(self.repo.posts,[])

    def test_rerun_pending_verification_never_resends_post(self):
        service=self.prepare('github_ci_rerun')
        with patch.object(self.repo,'post',return_value={}) as post:
            self.assertEqual(self.approve(service)['state'],'submitted')
            self.assertEqual(service.verify()['state'],'submitted')
            self.repo.attempt+=1
            result=service.verify()
            self.assertEqual(result['state'],'completed')
            self.assertIn('성공 여부는 별도',result['result'])
            self.assertEqual(post.call_count,1)
            self.assertEqual(post.call_args.args[0],'/actions/runs/123/rerun-failed-jobs')

    def test_partial_mutation_is_recorded_without_retry(self):
        service=self.prepare('github_issue_update')
        original=self.repo.post
        def post(path,body):
            if path.endswith('/assignees'):
                raise ServiceError('GitHub','permission','권한 부족',403)
            return original(path,body)
        with patch.object(self.repo,'post',side_effect=post):
            result=self.approve(service)
        self.assertEqual(result['state'],'partial')
        self.assertEqual(len(self.repo.posts),1)
        self.assertEqual(self.store.action_read(result['id'])['state'],'partial')
        with self.assertRaises(ValueError): service.execute()

    def test_lost_response_is_unknown_and_not_retried(self):
        service=self.prepare()
        original=self.repo.post
        def lost(path,body):
            original(path,body)
            raise ServiceError('GitHub','timeout','시간 초과')
        with patch.object(self.repo,'post',side_effect=lost):
            result=self.approve(service)
        self.assertEqual(result['state'],'unknown')
        self.assertEqual(len(self.repo.posts),1)
        with self.assertRaises(ValueError): service.execute()

    def test_audit_failure_prevents_claim_or_external_request(self):
        service=self.prepare()
        with patch.object(self.store,'execute',side_effect=AuditError('disk failure')):
            with self.assertRaises(AuditError):
                service.claim(service.proposal['id'],service.proposal['digest'])
        self.assertEqual(self.repo.posts,[])
        service.claim(service.proposal['id'],service.proposal['digest'])
        with patch.object(self.store,'action_update',side_effect=AuditError('disk failure')):
            result=service.execute()
        self.assertEqual(result['state'],'failed')
        self.assertEqual(self.repo.posts,[])

    def test_secret_draft_and_unknown_action_never_write(self):
        with self.assertRaises(TransmissionBlocked): self.prepare(body='password="privatevalue123456"')
        with self.assertRaises(ValueError):
            WriteService(self.repo,self.store,demo=True).prepare('delete_repository',{},self.run_id)
        self.assertEqual(self.repo.posts,[])

    def test_concurrent_execution_uses_one_post(self):
        service=self.prepare()
        service.claim(service.proposal['id'],service.proposal['digest'])
        entered,release=threading.Event(),threading.Event()
        original=self.repo.post
        def slow(path,body):
            entered.set()
            if not release.wait(5): raise RuntimeError('test timeout')
            return original(path,body)
        with patch.object(self.repo,'post',side_effect=slow):
            thread=threading.Thread(target=service.execute)
            thread.start()
            try:
                self.assertTrue(entered.wait(5))
                with self.assertRaises(ValueError): service.execute()
            finally:
                release.set(); thread.join(5)
        self.assertFalse(thread.is_alive())
        self.assertEqual(len(self.repo.posts),1)

    def test_real_agent_only_prepares_action(self):
        selection={**plan('github_issue_create',['github']), 'write_params':{
            'title':'New issue','body':'Draft body','labels':['bug'],'assignees':[],'issue_number':0,'failed_only':True}}
        model=Model(selection)
        agent=ChatAgent(github='demo/project',api_key='fake',github_token='fake-token',transport=model,audit_store=self.store)
        agent.sources['github']=self.repo
        answer=agent.ask('이슈 생성 처리안 준비')
        self.assertEqual(agent.last_run['state'],'승인 대기',answer)
        self.assertEqual(agent.write_service.proposal['state'],'prepared')
        self.assertEqual(len(model.requests),1)
        self.assertEqual(self.repo.posts,[])

    def test_model_cannot_invent_target_or_use_another_repository_url(self):
        selection={**plan('github_pr_comment',['github']),'pr_number':42,'write_params':{'body':'Review draft'}}
        for question in ('PR에 리뷰 의견을 등록해줘','https://github.com/other/project/pull/42에 리뷰 의견 등록해줘'):
            model=Model(selection)
            agent=ChatAgent(github='demo/project',api_key='fake',github_token='fake-token',transport=model,audit_store=self.store)
            agent.sources['github']=self.repo
            answer=agent.ask(question)
            self.assertEqual(agent.last_run['state'],'확인 질문',answer)
            self.assertEqual(agent.last_run['trace'],[])
            self.assertEqual(self.repo.posts,[])


class WriteTransportTests(unittest.TestCase):
    def test_empty_accepted_response_is_valid(self):
        for status in (201,202,204):
            with self.subTest(status=status):
                response=io.BytesIO(b'')
                response.status=status
                with patch('agent.urllib.request.urlopen',return_value=response) as send:
                    self.assertEqual(api('https://api.github.com/repos/a/b/actions/runs/1/rerun','fake-token',{}),{})
                self.assertEqual(send.call_args.args[0].get_method(),'POST')

    def test_bad_token_header_is_never_exposed_or_sent(self):
        with patch('agent.urllib.request.urlopen') as send:
            with self.assertRaises(ServiceError) as error:
                api('https://api.github.com/repos/a/b','private-token\nother')
        self.assertNotIn('private-token',str(error.exception))
        send.assert_not_called()


class WorkspaceWriteTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.workspace=Workspace(demo=True,data_dir=self.temp.name)
        self.addCleanup(self.workspace.audit.close)

    def prepare(self):
        self.workspace.mutate('/api/chat',{'question':'로그인 오류 이슈 생성해줘'})
        deadline=time.monotonic()+5
        while self.workspace.busy and time.monotonic()<deadline:
            time.sleep(0.01)
        self.assertFalse(self.workspace.busy)
        action=self.workspace.snapshot()['action']
        self.assertEqual(action['state'],'prepared')
        return {'id':action['id'],'digest':action['digest']}

    def test_settings_change_cancels_old_approval(self):
        action=self.prepare()
        self.workspace.mutate('/api/settings',{'model':'new-model','demo':True})
        self.assertEqual(self.workspace.audit.action_read(action['id'])['state'],'cancelled')
        with self.assertRaises(ValueError): self.workspace.mutate('/api/actions/approve',action)

    def test_fingerprint_change_rejects_approval_even_without_reset(self):
        action=self.prepare()
        self.workspace.github_token='changed-token'
        with self.assertRaises(ValueError): self.workspace.mutate('/api/actions/approve',action)
        self.assertEqual(self.workspace.audit.action_read(action['id'])['state'],'cancelled')

    def test_restart_cannot_resume_draft_from_audit_metadata(self):
        action=self.prepare()
        restarted=Workspace(demo=True,data_dir=self.temp.name)
        try:
            self.assertIsNone(restarted.snapshot()['action'])
            with self.assertRaises(ValueError): restarted.mutate('/api/actions/approve',action)
            record=restarted.audit.action_read(action['id'])
            self.assertNotIn('데모 처리안',json.dumps(record,ensure_ascii=False))
        finally:
            restarted.audit.close()

    def test_expiry_is_reflected_in_run_and_does_not_write(self):
        action=self.prepare()
        service=self.workspace.approval_service
        service.deadline=0
        with self.assertRaises(ValueError): self.workspace.mutate('/api/actions/approve',action)
        self.assertEqual(self.workspace.run['state'],'취소')
        self.assertEqual(len(service.repo.issues),1)

    def test_worker_start_failure_is_not_a_stuck_or_reusable_approval(self):
        action=self.prepare()
        service=self.workspace.approval_service
        with patch('ui.threading.Thread.start',side_effect=RuntimeError('no threads')):
            with self.assertRaises(ValueError): self.workspace.mutate('/api/actions/approve',action)
        self.assertFalse(self.workspace.busy)
        self.assertEqual(service.proposal['state'],'failed')
        self.assertEqual(len(service.repo.issues),1)


if __name__=='__main__':
    unittest.main()
