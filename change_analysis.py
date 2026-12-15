"""Bounded evidence collection for incident, impact and test-gap runbooks."""
from datetime import datetime
from pathlib import PurePosixPath
import re

BOOKS = {'incident_trace', 'change_impact', 'test_gaps'}
TEST_PATH = re.compile(r'(^|/)(tests?|__tests__)(/|_)|(^|/)test_[^/]+|\.(test|spec)\.', re.I)


def plain_text(value):
    text = value.get('text', '') if isinstance(value, dict) else str(value)
    return '\n'.join(re.sub(r'^\d+:\s?', '', line) for line in text.splitlines())


def timestamp(value):
    if not isinstance(value, str):
        raise ValueError('timestamp must be text')
    date = datetime.fromisoformat(value.strip().replace('Z', '+00:00'))
    if date.tzinfo is None:
        raise ValueError('timezone required')
    return date


def validate_target(runner):
    """Return a clarification before tools run when mandatory inputs are missing."""
    plan, book = runner.plan, runner.record['runbook']
    if book not in BOOKS:
        return ''
    if len(plan['sources']) != 1:
        return '한 번에 조사할 저장소 하나를 지정해 주세요. 로컬 또는 GitHub 중 어느 대상인가요?'
    source = plan['sources'][0]
    if plan['pr_number'] and source != 'github':
        return 'PR 기반 조사에는 GitHub 저장소 연결과 PR 번호가 필요합니다.'
    if book == 'change_impact' and not (plan['path'] or plan['pr_number'] or plan['refs'].get(source)):
        return '영향을 조사할 파일 경로·함수 이름과 파일 경로, PR 번호 또는 커밋 SHA를 알려주세요.'
    if book == 'incident_trace':
        if not getattr(runner.agent, 'error_log', '') and not plan['log_path']:
            return '장애 변경 추적에는 오류 로그가 필요합니다. 오류 로그 첨부 또는 로그 파일 경로를 제공해 주세요.'
        if not plan.get('incident_at') and not plan['refs'].get(source):
            return '장애 발생 시각(예: 2026-12-15T10:00:00+09:00) 또는 장애가 발생한 배포 커밋 SHA를 알려주세요.'
        if plan.get('incident_at'):
            try:
                timestamp(plan['incident_at'])
            except (ValueError, TypeError):
                return '장애 시각은 시간대가 있는 ISO 형식으로 알려주세요. 예: 2026-12-15T10:00:00+09:00.'
    return ''


def normalize_target(runner):
    """Recover explicit commit/time inputs; never accept an invented incident boundary."""
    plan = runner.plan
    if runner.record['runbook'] not in BOOKS or len(plan['sources']) != 1:
        return
    source = plan['sources'][0]
    text = runner.question
    shas = list(dict.fromkeys(re.findall(r'(?<![0-9a-fA-F])[0-9a-fA-F]{40}(?![0-9a-fA-F])', text)))
    if len(shas) == 1:
        plan['refs'][source] = shas[0]
        if plan.get('query') == shas[0]:
            plan['query'] = ''
    if runner.record['runbook'] == 'incident_trace':
        context = text + '\n' + '\n'.join(row['content'] for row in runner.agent.history if row['role']=='user')
        dates = re.findall(r'\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:Z|[+-]\d\d:\d\d)', context)
        provided = plan.get('incident_at', '')
        plan['incident_at'] = dates[0] if dates else provided if isinstance(provided, str) and re.match(r'\d{4}-\d\d-\d\dT', provided) and provided in context else ''
        ref = plan['refs'].get(source, '')
        if ref and ref not in context:
            plan['refs'][source] = ''


def execute(runner, step, stop):
    r, plan = runner, runner.plan
    source = plan['sources'][0]
    if step == 'incident_history':
        r.evidence.append({'source':source,'action':'incident_basis','result':{
            'incident_at':plan.get('incident_at') or None, 'requested_deployment_ref':plan['refs'].get(source) or None,
            'note':'incident_at이 null이면 장애 시각은 미제공. 커밋 작성시각을 장애 시각으로 바꾸지 마라. 배포 ref는 사용자 제공값이며 배포 사실은 미검증.'}})
        r.allowed = {'commits', 'commit'}
        rows = r.call(source, 'commits', count=plan['count'])
        selected = []
        for row in rows:
            if plan.get('incident_at'):
                try:
                    if timestamp(row.get('date', '')) > timestamp(plan['incident_at']):
                        continue
                except (ValueError, TypeError):
                    r.record['limitations'].append('시각을 확인할 수 없는 커밋은 장애 이전 후보에서 제외했습니다.')
                    continue
            selected.append(row['sha'])
        if not selected:
            raise stop('조회한 최근 커밋 범위에 장애 시각 이전 후보가 없습니다. 배포 커밋 SHA 또는 조회 범위를 확인하세요.')
        r.changed_paths = []
        for sha in selected:
            diff = r.call(source, 'commit', ref=sha)
            r.changed_paths.extend(row['filename'] for row in diff.get('files', []))
        r.contexts[source].update(sha=selected[0], ref=selected[0], file_scope='장애 이전 후보 기준 커밋의 파일')
        r.references.append(f'{source}: 장애 이전 코드 기준 `{selected[0]}`')
        r.record['limitations'].append(f'기준 커밋에서 최근 최대 {plan["count"]}개만 조회해 장애 시각 이후를 제외했습니다. '
                                      '커밋 작성시각 기준이며 전체 배포 이력·실제 운영 배포 여부는 미확인입니다. 후보 순위는 원인 확정이 아닙니다.')
    elif step == 'change_target':
        r.changed_paths = []
        if plan['pr_number']:
            r.allowed = {'pr_details', 'pr_files'}
            r.pr = r.call(source, 'pr_details', number=plan['pr_number'])
            r.contexts[source].update(sha=r.pr['head_sha'], ref=r.pr['head_ref'], branch=r.pr['head_ref'], file_scope='PR head 커밋')
            diff = r.call(source, 'pr_files', number=plan['pr_number'], expected_head=r.pr['head_sha'], expected_base=r.pr['base_sha'])
            r.changed_paths = [row['filename'] for row in diff.get('files', [])]
        elif r.record['runbook'] == 'test_gaps' or not plan['path']:
            r.allowed = {'commit'}
            sha = r.contexts[source].get('sha')
            if not sha:
                raise stop('분석할 커밋이 없습니다. 커밋 SHA 또는 PR 번호를 제공해 주세요.')
            diff = r.call(source, 'commit', ref=sha)
            r.changed_paths = [row['filename'] for row in diff.get('files', [])]
        else:
            r.changed_paths = [plan['path']]
            r.record['limitations'].append('파일 현재 상태의 정적 영향 후보 조사입니다. 예정 변경의 diff와 런타임 호출 관계는 미확인입니다.')
        if plan['path'] and plan['path'] not in r.changed_paths:
            raise stop('지정한 파일이 조회한 변경 범위에 없습니다. 파일 경로·PR·커밋을 확인하세요.')
    elif step == 'change_code':
        available = r.inventory[source]
        paths = list(dict.fromkeys(getattr(r, 'changed_paths', [])))
        if r.record['runbook'] == 'incident_trace':
            paths.sort(key=lambda p: not any(frame == p or frame.endswith('/' + p) for frame in r.error_frames))
        if plan['path']:
            paths = [plan['path']]
        r.target_reads, r.reference_queries = [], []
        r.allowed = {'read'}
        for path in [p for p in paths if p in available][:2]:
            value = r.call(source, 'read', path=path)
            r.target_reads.append(path)
            text = plain_text(value)
            names = re.findall(r'(?:async\s+def|def|class|function|func|const|let)\s+([A-Za-z_]\w*)', text)
            explicit = re.fullmatch(r'[A-Za-z_]\w*', plan.get('query', ''))
            if explicit and not re.search(r'(?<!\w)' + re.escape(explicit[0]) + r'(?!\w)', text):
                raise stop('지정한 심볼을 대상 파일 본문에서 확인하지 못했습니다. 파일 경로와 심볼 이름을 확인하세요.')
            query = explicit[0] if explicit else next((n for n in names if not n.startswith('test_')), PurePosixPath(path).stem)
            r.reference_queries.append(query)
        if not r.target_reads:
            raise stop('허용 범위에서 변경 대상 본문을 읽지 못했습니다. 삭제·제외·잘린 목록의 파일은 미조사입니다.')
        r.record['limitations'].append(f'변경 대상 {len(paths)}개 중 최대 2개 본문을 읽었습니다. '
                                      '검색용 심볼은 파일당 한 개이며 오버로드·동적 호출·다른 심볼은 미확인입니다.')
        if r.record['runbook'] == 'incident_trace':
            matched = [p for p in paths if any(frame == p or frame.endswith('/' + p) for frame in r.error_frames)]
            r.evidence.append({'source': source, 'action': 'incident_correlation',
                               'result': {'stack_changed_paths': matched,
                                          'note': '스택과 변경 경로의 교집합일 뿐 인과관계 증거는 아님'}})
    elif step == 'change_references':
        r.allowed = {'references'}
        r.related_tests = []
        for query in dict.fromkeys(r.reference_queries):
            data = r.call(source, 'references', query=query)
            r.related_tests.extend(row['path'] for row in data.get('matches', []) if TEST_PATH.search(row['path']))
        r.record['limitations'].append('참조는 허용한 파일의 텍스트 일치 후보입니다. 실제 호출 그래프·실행 경로·영향 확정은 아닙니다.')
    elif step == 'change_tests':
        r.allowed = {'read'}
        r.test_reads = []
        for path in list(dict.fromkeys(r.related_tests))[:2]:
            r.call(source, 'read', path=path)
            r.test_reads.append(path)
        if not r.test_reads:
            r.record['limitations'].append('검색 범위에서 관련 테스트 참조를 찾지 못했습니다. 테스트 부재·미커버를 확정할 수 없습니다.')
        r.record['limitations'].append('테스트 본문은 최대 2개만 정적으로 검토합니다. 테스트 실행·커버리지 측정은 하지 않았습니다.')
    else:
        return False
    return True


def missing(runner):
    r = runner
    if r.record['runbook'] not in BOOKS:
        return []
    missing = []
    if not getattr(r, 'target_reads', []):
        missing.append('변경 대상 코드 본문')
    if r.record['runbook'] != 'incident_trace':
        source = r.plan['sources'][0]
        if not r.results.get((source, 'references')):
            missing.append('실제 본문 참조 검색')
        if getattr(r, 'related_tests', []) and not getattr(r, 'test_reads', []):
            missing.append('관련 테스트 본문')
    return missing


def answer_issues(runner, answer):
    issues = []
    if runner.record['runbook'] == 'incident_trace':
        if not runner.plan.get('incident_at') and re.search(r'장애(?:\s*발생)?\s*시각\s*[:：]\s*[`"\']?\d{4}-', answer):
            issues.append('장애 시각은 제공되지 않았다. 커밋 날짜를 장애 시각으로 인용하지 마라.')
        if re.search(r'직접적인\s*원인으로|원인(?:으로|이라고)\s*확정', answer):
            issues.append('장애 원인을 확정하거나 직접 원인이라고 표현하지 말고 근거가 있는 후보와 반증 방법만 제시하라.')
    if runner.record['runbook'] in BOOKS and re.search(r'완전한\s*(?:테스트\s*)?커버리지를\s*제공|부작용.{0,12}가능성이\s*낮', answer):
        issues.append('정적 후보 조사만으로 완전한 커버리지나 낮은 부작용 가능성을 보장하지 마라.')
    return issues
