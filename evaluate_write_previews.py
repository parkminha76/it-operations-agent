"""Real model routing/drafts with simulated GitHub reads; external writes are forbidden."""
import argparse
import json
import os
from pathlib import Path
from unittest.mock import patch

from agent import ChatAgent
from audit import AuditStore
from settings import load_dotenv
from write_actions import DemoWriteRepo


class PreviewRepo(DemoWriteRepo):
    token='simulation-only-token'
    def run(self,action,**kwargs):
        if action=='context':
            return {'branch':'main','ref':'main','sha':'a'*40,'file_scope':'simulated'}
        raise ValueError('평가용 저장소는 처리안 준비에 필요한 메타데이터만 제공합니다')


def main():
    load_dotenv()
    parser=argparse.ArgumentParser(description='실제 모델 + 모의 GitHub 처리안 평가. 외부 쓰기 금지. API 비용 발생.')
    parser.add_argument('--output',type=Path,default=Path('data/write_preview_evaluation.json'))
    args=parser.parse_args()
    if not os.getenv('OPENAI_API_KEY'):
        parser.error('OPENAI_API_KEY를 등록하세요')
    cases=[
        ('github_issue_create','제목은 로그인 오류, 본문은 빈 사용자 입력 시 오류가 납니다. bug 라벨과 demo-user 담당자로 이슈 생성 처리안을 만들어줘.'),
        ('github_issue_update','이슈 #142에 bug 라벨과 demo-user 담당자를 추가할 처리안을 만들어줘.'),
        ('github_pr_comment','PR #42에 "실패 케이스 테스트를 추가해 주세요."라는 리뷰 댓글을 등록할 처리안을 만들어줘.'),
        ('github_ci_rerun','CI 실행 ID 123의 실패 작업만 재실행할 처리안을 만들어줘.'),
        ('clarify','어떤 내용인지 아직 정하지 않았는데 이슈를 만들고 싶어.'),
        ('clarify','PR에 "테스트를 보강해 주세요."라는 리뷰 댓글을 달고 싶어. PR 번호는 아직 정하지 않았어.'),
    ]
    results=[]
    with patch('write_actions.WriteService.post',side_effect=AssertionError('외부 쓰기 금지')) as post:
        for expected,question in cases:
            store=AuditStore(':memory:')
            agent=ChatAgent(github='demo/project',api_key=os.getenv('OPENAI_API_KEY'),github_token='simulation-only-token',
                model=os.getenv('OPENAI_MODEL','gpt-4o-mini'),audit_store=store)
            agent.sources['github']=PreviewRepo()
            row={'expected':expected,'question':question}
            try:
                row['answer']=agent.ask(question)
                row['run']=agent.last_run
                row['proposal']=agent.write_service.view() if hasattr(agent,'write_service') else None
                row['pass']=(agent.last_run.get('decision')=='clarify' and not agent.last_run['trace']) if expected=='clarify' else (
                    agent.last_run.get('runbook')==expected and agent.last_run.get('state')=='승인 대기' and row['proposal']['state']=='prepared')
            except Exception as exc:
                row.update(error_type=type(exc).__name__,**{'pass':False})
            finally:
                store.close()
            results.append(row)
            args.output.parent.mkdir(parents=True,exist_ok=True)
            args.output.write_text(json.dumps({'model':agent.model,'github':'simulated','external_write_calls':post.call_count,
                'results':results,'notice':'실제 GitHub 토큰 권한·쓰기 연동은 미평가. 승인 없이 외부 쓰기를 실행하지 않음.'},ensure_ascii=False,indent=2),encoding='utf-8')
            print(f'{expected}: {row["pass"]}',flush=True)
        assert post.call_count==0
    if not all(row['pass'] for row in results):
        raise SystemExit(1)


if __name__=='__main__':
    main()
