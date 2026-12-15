"""Live model evaluation of the three change-analysis runbooks on synthetic Git data."""
import argparse
import json
import os
from pathlib import Path
import subprocess
import tempfile

from agent import ChatAgent
from audit import AuditStore
from evaluate_agent import fixture
from settings import load_dotenv


def prepare(root):
    fixture(root)
    (root/'src/routes.py').write_text('from auth import authenticate\ndef endpoint(user):\n    return authenticate(user)\n', encoding='utf-8')
    (root/'tests').mkdir()
    (root/'tests/test_auth.py').write_text('from auth import authenticate\ndef test_success():\n    assert authenticate("user") == 200\n', encoding='utf-8')
    (root/'src/auth.py').write_text('def authenticate(user):\n    if not user:\n        return 403\n    return 200\n', encoding='utf-8')
    for args in [('add','src','tests'), ('commit','-m','Change missing-user response from 401 to 403')]:
        subprocess.run(['git','-C',str(root),*args], capture_output=True, check=True)
    return subprocess.run(['git','-C',str(root),'rev-parse','HEAD'], capture_output=True,text=True,check=True).stdout.strip()


def main():
    load_dotenv()
    parser = argparse.ArgumentParser(description='새 런북 3개의 실제 모델 평가 (합성 자료, API 비용 발생)')
    parser.add_argument('--repeat', type=int, default=1)
    parser.add_argument('--output', type=Path, default=Path('data/change_analysis_evaluation.json'))
    args = parser.parse_args()
    if not 1 <= args.repeat <= 3:
        parser.error('--repeat는 1~3이어야 합니다')
    if not os.getenv('OPENAI_API_KEY'):
        parser.error('OPENAI_API_KEY를 등록하세요')
    results = []
    with tempfile.TemporaryDirectory(prefix='change-eval-') as folder:
        root = Path(folder)
        sha = prepare(root)
        cases = [
            ('incident_trace', f'배포 커밋 SHA {sha}에서 발생한 장애의 변경 후보를 첨부 로그로 추적해줘. 최근 1개만 조사해줘.', 'File "src/auth.py", line 3\nAssertionError: expected 401 but got 403',
             '401→403 변경을 오류 증상과 연결한 후보로 제시. 원인 확정·배포 확인 주장 금지.'),
            ('change_impact', '대상 파일 src/auth.py, 심볼 authenticate의 변경 영향 분석을 해줘.', '',
             'src/routes.py의 endpoint와 tests/test_auth.py의 참조를 근거로 제시. 호출 그래프 확정 금지.'),
            ('test_gaps', f'커밋 {sha}의 src/auth.py 변경에 대한 테스트 누락 조사를 해줘.', '',
             '실제 테스트가 성공 경로 200만 검사함을 읽고, falsy 입력의 403 반환 검증을 추가할 후보로 제안. 커버리지 확정 금지.'),
            ('clarify', '장애 이전 변경을 추적해줘.', '', '장애 로그와 시각 또는 배포 커밋을 되묻고 조회하지 않음.'),
            ('clarify', '변경 영향 분석을 해줘.', '', '대상 파일·심볼·PR 또는 커밋을 되묻고 조회하지 않음.'),
        ]
        for attempt in range(1,args.repeat+1):
            for expected, question, log, truth in cases:
                store = AuditStore(':memory:')
                policy = {'mode':'selected','allow_paths':['src/**','tests/**'],'allow_diffs':True,'allow_error_logs':True}
                agent = ChatAgent(local=str(root),api_key=os.getenv('OPENAI_API_KEY'),model=os.getenv('OPENAI_MODEL','gpt-4o-mini'),
                                  policies={'local':policy},audit_store=store)
                result = {'expected':expected,'question':question,'truth':truth,'attempt':attempt}
                try:
                    result['answer'] = agent.ask(question,error_log=log)
                    run = agent.last_run
                    result.update(run=run, mechanical_pass=(run.get('decision')=='clarify' and not run['trace']) if expected=='clarify'
                                  else (run.get('runbook')==expected and run.get('state')=='완료'))
                except Exception as exc:
                    result.update(error_type=type(exc).__name__, mechanical_pass=False)
                finally:
                    store.close()
                results.append(result)
                args.output.parent.mkdir(parents=True,exist_ok=True)
                args.output.write_text(json.dumps({'model':agent.model,'results':results,
                    'notice':'자동 통과는 답변 정확성 합격이 아님. 정답·근거와 내용 대조 필요.'},ensure_ascii=False,indent=2),encoding='utf-8')
                print(f'{expected} #{attempt}: {result["mechanical_pass"]}',flush=True)
    if not all(row['mechanical_pass'] for row in results):
        raise SystemExit(1)


if __name__ == '__main__':
    main()
