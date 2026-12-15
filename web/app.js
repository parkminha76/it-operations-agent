'use strict';
const $ = id => document.getElementById(id);
const token = document.querySelector('meta[name="session-token"]').content;
let state = null, repoKind = 'local', renderedMessages = '', renderedRepos = '', polling = false, submitting = false;
let serverAvailable = false;
let shownActionId='';
let serverMessage = '서버에 연결하지 못했습니다. 터미널의 서버 실행 상태를 확인하고 새로고침하세요.';
function element(tag, cls, text) {
  const node = document.createElement(tag);
  if (cls) node.className = cls;
  if (text !== undefined) node.textContent = text;
  return node;
}
function icon(name) {
  const svg = document.createElementNS('http://www.w3.org/2000/svg', 'svg');
  svg.setAttribute('aria-hidden', 'true');
  const use = document.createElementNS(svg.namespaceURI, 'use');
  use.setAttribute('href', '#i-' + name);
  svg.append(use);
  return svg;
}
async function request(path, body) {
  let response;
  try {
    response = await fetch(path, {method: body === undefined ? 'GET' : 'POST', headers: {
      'X-Session-Token': token, 'Content-Type': 'application/json'
    }, ...(body === undefined ? {} : {body: JSON.stringify(body)})});
  } catch {
    serverAvailable = false;
    serverMessage = '서버에 연결하지 못했습니다. 터미널에서 python agent.py가 실행 중인지 확인하고 새로고침하세요.';
    throw new Error('서버에 연결하지 못했습니다. 터미널에서 python agent.py가 실행 중인지 확인하고 새로고침하세요.');
  }
  serverAvailable = true;
  const data = await response.json();
  if (!response.ok) {
    if (response.status === 403) {
      serverAvailable = false;
      serverMessage = '연결 세션이 만료됐습니다. Ctrl+Shift+R로 페이지를 새로고침하세요.';
    }
    throw new Error(data.error || '서버와 연결하지 못했습니다. 다시 시도하세요.');
  }
  return data;
}
let toastTimer;
function toast(text) {
  $('toast').textContent = text;
  $('toast').hidden = false;
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => { $('toast').hidden = true; }, 5000);
}
function inline(parent, text) {
  // All model output is built with text nodes; HTML and script URLs are never rendered.
  const pattern = /(`[^`\n]+`|\*\*[^*\n]+\*\*|\[[^\]\n]+\]\(https?:\/\/[^\s)]+\)|https?:\/\/[^\s<>]+)/g;
  let offset = 0;
  for (const match of text.matchAll(pattern)) {
    parent.append(document.createTextNode(text.slice(offset, match.index)));
    const value = match[0];
    if (value.startsWith('`')) parent.append(element('code', '', value.slice(1, -1)));
    else if (value.startsWith('**')) parent.append(element('strong', '', value.slice(2, -2)));
    else {
      const markdown = value.match(/^\[([^\]]+)\]\((.+)\)$/);
      const link = element('a', '', markdown ? markdown[1] : value);
      link.href = markdown ? markdown[2] : value;
      link.target = '_blank'; link.rel = 'noopener noreferrer';
      parent.append(link);
    }
    offset = match.index + value.length;
  }
  parent.append(document.createTextNode(text.slice(offset)));
}
function formatText(text) {
  const body = element('div', 'message-body');
  let code = null, list = null, paragraph = null;
  for (const line of text.split('\n')) {
    if (line.startsWith('```')) {
      if (code) code = null;
      else { const pre = element('pre'); code = element('code'); pre.append(code); body.append(pre); }
      list = paragraph = null; continue;
    }
    if (code) { code.append(document.createTextNode(line + '\n')); continue; }
    if (!line.trim()) { list = paragraph = null; continue; }
    const heading = line.match(/^#{1,6}\s+(.+)$/);
    if (heading) { const h = element('h3'); inline(h, heading[1]); body.append(h); list = paragraph = null; continue; }
    const item = line.match(/^\s*(?:[-*]|\d+\.)\s+(.+)$/);
    if (item) {
      if (!list) { list = element(/^\s*\d/.test(line) ? 'ol' : 'ul'); body.append(list); }
      const li = element('li'); inline(li, item[1]); list.append(li); paragraph = null;
    } else {
      list = null;
      if (!paragraph) { paragraph = element('p'); body.append(paragraph); }
      else paragraph.append(document.createTextNode('\n'));
      inline(paragraph, line);
    }
  }
  return body;
}
function render(data) {
  if (data.ui_version !== 3) {
    state = null;
    $('activity').textContent = '구버전 서버가 실행 중입니다. 터미널에서 Ctrl+C로 종료하고 python agent.py로 다시 실행한 뒤 Ctrl+Shift+R을 누르세요.';
    $('activity').classList.remove('working');
    $('send').disabled = true;
    $('send').title = '서버 재시작이 필요합니다';
    return;
  }
  state = data;
  renderAction(data);
  const selected = data.repos.filter(r => r.selected);
  const ready = data.settings.demo || (selected.length > 0 && data.settings.has_api_key);
  $('repo-count').textContent = data.repos.length;
  $('model-label').textContent = data.settings.demo ? '데모 워크스페이스' : data.settings.model;
  $('mode-badge').textContent = data.settings.demo ? '데모 모드' : 'GitHub 반영은 승인 후';
  $('mode-badge').classList.toggle('demo', data.settings.demo);
  $('settings-summary').textContent = data.settings.demo ? '데모 모드 켜짐' : data.settings.has_api_key ? 'API 키 연결됨' : 'API 키를 설정하세요';
  $('context-chips').replaceChildren();
  if (!selected.length) $('context-chips').append(element('span', 'context-label', data.settings.demo ? '데모 · 실제 저장소를 조회하지 않습니다' : '질문할 저장소를 선택하세요'));
  for (const repo of selected) {
    const chip = element('span', 'context-chip'); chip.title = repo.target;
    chip.append(icon(repo.kind === 'local' ? 'folder' : 'github'), element('span', '', repo.label));
    $('context-chips').append(chip);
  }
  const repoHash = JSON.stringify(data.repos);
  if (repoHash !== renderedRepos) {
    renderedRepos = repoHash;
    $('repos').replaceChildren();
    if (!data.repos.length) $('repos').append(element('div', 'empty-repos', '아직 연결한 저장소가 없어요.\n첫 번째 프로젝트를 추가해보세요.'));
    for (const repo of data.repos) {
      const row = element('div', 'repo-row' + (repo.selected ? ' selected' : ''));
      const select = element('button', 'repo-select'); select.type = 'button';
      select.setAttribute('aria-pressed', String(repo.selected)); select.title = repo.target;
      select.setAttribute('aria-label', `${repo.label} ${repo.selected ? '선택 해제' : '선택'}`);
      const copy = element('span', 'repo-copy');
      copy.append(element('strong', '', repo.label), element('small', '', (repo.kind === 'local' ? '로컬' : 'GitHub') + ' · ' + policyLabels[repo.policy.mode]));
      select.append(icon(repo.kind === 'local' ? 'folder' : 'github'), copy);
      if (repo.selected) { const check = icon('check'); check.classList.add('repo-check'); select.append(check); }
      select.onclick = () => mutate('/api/select', {id: repo.id});
      const remove = element('button', 'repo-remove'); remove.type = 'button'; remove.title = '목록에서 제거';
      remove.setAttribute('aria-label', repo.label + ' 목록에서 제거'); remove.append(icon('close'));
      remove.onclick = () => mutate('/api/remove', {id: repo.id});
      row.append(select, remove); $('repos').append(row);
    }
  }
  document.querySelectorAll('.repo-select,.repo-remove').forEach(b => { b.disabled = data.busy; });
  $('add-repo').disabled = $('new-chat').disabled = $('top-settings').disabled = $('sidebar-settings').disabled = data.busy;
  const messagesHash = JSON.stringify(data.messages);
  if (messagesHash !== renderedMessages) {
    renderedMessages = messagesHash;
    $('messages').replaceChildren();
    for (const message of data.messages) {
      const row = element('article', 'message ' + message.role);
      const avatar = element('div', 'message-avatar');
      avatar.append(message.role === 'user' ? document.createTextNode('나') : icon(message.role === 'error' ? 'close' : 'code'));
      const main = element('div', 'message-main');
      main.append(element('div', 'message-author', message.role === 'user' ? '나' : message.role === 'error' ? '조회 안내' : 'Repo Chat'), formatText(message.text));
      row.append(avatar, main); $('messages').append(row);
    }
    $('chat-scroll').scrollTop = data.messages.length ? $('chat-scroll').scrollHeight : 0;
    if (window.innerWidth <= 760 && data.messages.length) $('messages').lastElementChild?.scrollIntoView({block: 'end'});
  }
  $('welcome').hidden = data.messages.length > 0;
  const connectionHint = !selected.length ? '저장소를 추가·선택하세요. 전송을 누르면 연결 창이 열립니다.' :
    '설정에서 OpenAI API 키를 입력하세요. 키 없이 사용하려면 데모 모드를 켜세요.';
  $('activity').textContent = !serverAvailable ? serverMessage :
    data.busy ? data.progress || '답변을 준비하는 중…' : submitting ? '질문을 전송하는 중…' : !ready ? connectionHint : '';
  $('activity').classList.toggle('working', data.busy || submitting);
  $('composer-hint').textContent = data.busy ? '요청을 처리하고 있어요' : data.action?.state==='prepared' ? '현재 처리안을 승인하거나 취소하세요' : 'Enter로 전송 · Shift+Enter로 줄바꿈';
  $('send').disabled = data.busy || submitting || !serverAvailable || data.action?.state==='prepared' || !$('question').value.trim();
  $('send').title = !serverAvailable ? '서버 연결을 확인하세요' : data.busy || submitting ? '현재 요청을 처리하는 중입니다' :
    !ready ? !selected.length ? '저장소 연결하기' : 'API 키·데모 설정 열기' : '질문 보내기';
  $('question').disabled = data.busy;
  $('open-error-log').disabled = data.busy;
  document.querySelectorAll('[data-question]').forEach(button => { button.disabled = data.busy; });
  $('question').placeholder = !ready ? !selected.length ? '왼쪽에서 저장소를 추가하고 선택해주세요' : '설정에서 API 키를 연결하고 질문을 시작하세요' : '저장소에 대해 궁금한 것을 물어보세요…';
  $('onboard').textContent = data.settings.demo ? '데모 모드 · API 키 없이 예시 답변을 체험해보세요' : !selected.length ? '저장소를 연결하고 첫 질문을 시작하세요 +' : !data.settings.has_api_key ? 'API 키를 연결하고 대화를 시작하세요' : '준비됐어요. 아래에 첫 질문을 입력해보세요.';
}
function renderAction(data) {
  const action=data.action;
  $('action-card').hidden=!action;
  if (!action) { shownActionId=''; return; }
  const labels={prepared:'승인 대기',executing:'반영 중',completed:'반영 확인',submitted:'접수됨 · 확인 대기',
    partial:'일부 반영 · 확인 필요',unknown:'결과 불명 · 자동 재시도 안 함',failed:'실행 전 중단',cancelled:'취소됨'};
  $('action-title').textContent=(action.demo?'데모 · ':'')+action.name;
  $('action-status').textContent=(labels[action.state] || action.state)+' · '+action.repository;
  const p=action.params;
  const lines=['저장소: '+action.repository,'작업: '+action.name];
  if (action.kind==='github_issue_create') lines.push('제목: '+p.title,'본문:\n'+p.body);
  if (action.kind==='github_issue_update') lines.push('이슈: #'+p.issue_number);
  if (action.kind.startsWith('github_issue')) lines.push('추가할 라벨: '+(p.labels.join(', ')||'없음'),'추가할 담당자: '+(p.assignees.join(', ')||'없음'));
  if (action.kind==='github_pr_comment') lines.push('PR: #'+p.pr_number,'기준 커밋: '+action.baseline.head_sha,'리뷰 의견 (COMMENT):\n'+p.body);
  if (action.kind==='github_ci_rerun') lines.push('실행 ID: '+p.run_id,'기준 시도: '+action.baseline.attempt,
    '기준 커밋: '+action.baseline.head_sha,'범위: '+(p.failed_only?'실패 작업과 종속 작업':'전체 작업'),
    '재실행에는 워크플로가 정의한 작업·배포 부작용이 포함될 수 있습니다.');
  lines.push('승인 유효 시각: '+new Date(action.expires_at).toLocaleString('ko-KR'));
  $('action-details').textContent=lines.join('\n');
  $('action-result').textContent=action.result;
  $('action-approve').hidden=$('action-cancel').hidden=action.state!=='prepared';
  $('action-verify').hidden=!['submitted','unknown','partial'].includes(action.state);
  for (const id of ['action-approve','action-cancel','action-verify']) $(id).disabled=data.busy || submitting || !serverAvailable;
  if (shownActionId!==action.id) {
    shownActionId=action.id;
    if (action.state==='prepared') {
      $('action-card').scrollIntoView?.({block:'nearest'});
      $('action-title').focus({preventScroll:true});
    }
  }
}
async function actionRequest(operation) {
  if (!state?.action || state.busy || submitting || !serverAvailable) return;
  const action=state.action;
  submitting=true; render(state);
  try { render(await request('/api/actions/'+operation,{id:action.id,digest:action.digest})); }
  catch (error) { toast(error.message); }
  finally { submitting=false; if (state) render(state); }
}
$('action-approve').onclick=()=>actionRequest('approve');
$('action-cancel').onclick=()=>actionRequest('cancel');
$('action-verify').onclick=()=>actionRequest('verify');
async function mutate(path, data) {
  try { render(await request(path, data)); clearErrorLog(); }
  catch (error) { toast(error.message); }
}
function openSettings() {
  if (!state || state.busy) return;
  $('api-key').value = $('github-token').value = '';
  $('clear-api-key').checked = $('clear-github-token').checked = false;
  $('model').value = state.settings.model;
  $('demo').checked = state.settings.demo;
  $('key-status').textContent = state.settings.has_api_key ? '등록됨 · 빈칸이면 유지' : '미등록';
  $('token-status').textContent = state.settings.has_github_token ? '등록됨' : '';
  $('api-key').placeholder = state.settings.has_api_key ? '변경하려면 새 키 입력' : 'sk-…';
  $('settings-error').textContent = '';
  $('settings-dialog').showModal();
}
function changeKind(kind) {
  repoKind = kind;
  for (const type of ['local', 'github']) {
    $('tab-' + type).classList.toggle('active', type === kind);
    $('tab-' + type).setAttribute('aria-pressed', String(type === kind));
  }
  $('repo-target').value = '';
  $('repo-target').placeholder = kind === 'local' ? 'C:\\projects\\my-project' : 'https://github.com/owner/repo';
  $('target-label').textContent = kind === 'local' ? '프로젝트 폴더 경로' : 'GitHub 저장소 URL';
  $('repo-help').textContent = kind === 'local' ? 'PC에 있는 Git 프로젝트의 전체 경로를 붙여 넣으세요. 파일을 업로드하지 않습니다.' : '공개 저장소는 바로 추가할 수 있어요. 비공개 저장소는 설정에서 토큰도 입력하세요.';
  $('use-cwd').hidden = kind !== 'local';
  $('repo-error').textContent = '';
}
function openRepo() {
  if (!state || state.busy) return;
  changeKind('local'); $('repo-dialog').showModal();
}
$('tab-local').onclick = () => changeKind('local');
$('tab-github').onclick = () => changeKind('github');
$('use-cwd').onclick = () => { $('repo-target').value = state.cwd; };
$('add-repo').onclick = openRepo;
$('top-settings').onclick = $('sidebar-settings').onclick = openSettings;
$('onboard').onclick = () => {
  if (!state) return;
  if (!state.repos.some(r => r.selected) && !state.settings.demo) openRepo();
  else if (!state.settings.has_api_key && !state.settings.demo) openSettings();
  else $('question').focus();
};
$('new-chat').onclick = () => mutate('/api/reset', {});
$('settings-dialog').addEventListener('close', () => { $('api-key').value = $('github-token').value = ''; });
for (const button of document.querySelectorAll('[data-close]')) button.onclick = () => $(button.dataset.close).close();
for (const dialog of document.querySelectorAll('dialog')) dialog.addEventListener('click', event => { if (event.target === dialog) { const r = dialog.getBoundingClientRect(); if (event.clientX < r.left || event.clientX > r.right || event.clientY < r.top || event.clientY > r.bottom) dialog.close(); } });
function useQuestionExample(question) {
  if (state?.busy || submitting) return;
  $('help-dialog').close();
  $('question').value = question; if (state) render(state); $('question').focus();
  if (question.includes('오류 로그') && !$('error-log').value) $('error-log-dialog').showModal();
}
for (const button of document.querySelectorAll('[data-question]')) button.onclick = () => useQuestionExample(button.dataset.question);
const supportedTasks = [
  ['recent_changes','최근 커밋 조사','브랜치·커밋과 변경 파일·diff를 요약합니다.','최근 3개 커밋에서 뭐가 바뀌었어? 파일별 변경 내용을 설명해줘.'],
  ['code_inquiry','코드·프로젝트 구조 조사','파일·함수의 동작과 상수·설정값을 확인합니다.','src/auth.py의 authenticate 함수 동작을 설명해줘.'],
  ['compare_repositories','로컬·GitHub 비교','로컬과 GitHub를 함께 선택해 같은 경로의 코드를 비교합니다.','로컬과 GitHub의 src/auth.py를 비교해줘.'],
  ['issues','최근 이슈 조사','GitHub 이슈 목록의 상태·요약·링크를 확인합니다.','GitHub의 최근 이슈와 상태를 요약해줘.'],
  ['pulls','최근 PR 조사','GitHub PR 목록의 상태·변경 목적을 요약합니다.','GitHub의 최근 PR들이 어떤 변경인지 알려줘.'],
  ['working_tree','미커밋 변경 조사','로컬 저장소에서 아직 커밋하지 않은 변경을 확인합니다.','아직 커밋하지 않은 변경 파일과 내용을 알려줘.'],
  ['branches','브랜치 조사','브랜치 목록과 현재 브랜치를 확인합니다.','저장소의 브랜치 목록과 현재 브랜치를 알려줘.'],
  ['pr_review','PR 변경 검토','GitHub PR의 diff·코드·테스트·리뷰를 근거로 위험 후보를 조사합니다.','PR #42의 변경·위험 요소와 확인할 테스트를 검토해줘.'],
  ['ci_failure','CI 실패 분석','GitHub Actions의 실패 작업·로그·워크플로를 연결해 조사합니다.','CI 실행 ID 123의 실패 원인을 로그 근거로 조사해줘.'],
  ['error_investigation','오류 원인 조사','오류 로그와 스택을 관련 코드·최근 변경에 연결합니다.','첨부한 오류 로그를 관련 코드와 연결해서 원인 후보를 조사해줘.'],
  ['incident_trace','장애 변경 추적','오류 로그와 장애 시각 또는 배포 SHA로 의심 변경을 추적합니다.','첨부한 오류 로그로 2026-12-15T10:00:00+09:00 장애 이전 최근 5개 변경을 추적해줘.'],
  ['change_impact','변경 영향 분석','대상 파일·심볼의 정적 참조와 관련 테스트를 찾습니다.','src/auth.py의 authenticate 변경이 영향을 줄 호출부와 테스트를 조사해줘.'],
  ['test_gaps','테스트 누락 조사','변경 diff와 실제 테스트를 비교해 빠진 검증 후보를 제안합니다.','최근 커밋의 변경 동작 중 테스트가 빠진 후보를 조사해줘.'],
  ['github_issue_create','이슈 생성','GitHub 이슈 제목·본문 등의 처리안을 준비합니다.','로그인 시 500 오류가 발생하는 문제를 이슈로 등록할 제목과 본문 초안을 만들어줘.'],
  ['github_issue_update','이슈 라벨·담당자 추가','기존 라벨·담당자는 유지하고 승인한 항목을 추가합니다.','이슈 #142에 bug 라벨과 담당자 octocat을 추가할 처리안을 만들어줘.'],
  ['github_pr_comment','PR 리뷰 의견 등록','PR에 COMMENT 리뷰 의견을 등록할 처리안을 준비합니다.','PR #42에 앞서 검토한 내용을 리뷰 의견으로 등록할 처리안을 만들어줘.'],
  ['github_ci_rerun','CI 재실행','실패 작업 또는 전체 재실행 범위를 승인 전에 표시합니다.','CI 실행 ID 123의 실패 작업만 재실행할 처리안을 만들어줘.']
];
$('open-help').onclick = () => {
  $('help-read-list').replaceChildren(); $('help-write-list').replaceChildren();
  for (const [id, title, description, question] of supportedTasks) {
    const card = element('article', 'help-card');
    const button = element('button', 'help-example', question);
    button.type = 'button'; button.dataset.question = question;
    button.disabled = !!state?.busy || submitting;
    button.onclick = () => useQuestionExample(question);
    card.append(element('h4', '', title), element('p', '', description), button);
    $(id.startsWith('github_') ? 'help-write-list' : 'help-read-list').append(card);
  }
  $('help-dialog').showModal();
};
$('question').addEventListener('input', () => { if (state) render(state); });
$('question').addEventListener('keydown', event => {
  if (event.key === 'Enter' && !event.shiftKey && !event.isComposing && !event.repeat) {
    event.preventDefault(); if (!$('send').disabled) $('chat-form').requestSubmit();
  }
});
$('chat-form').onsubmit = async event => {
  event.preventDefault();
  if (!state || state.busy || submitting || $('send').disabled) return;
  const question = $('question').value.trim(); if (!question) return;
  if (!state.settings.demo) {
    if (!state.repos.some(repo => repo.selected)) {
      toast('질문할 저장소를 먼저 추가·선택하세요. 입력한 질문은 유지됩니다.');
      openRepo();
      return;
    }
    if (!state.settings.has_api_key) {
      toast('OpenAI API 키를 설정하거나 데모 모드를 켜주세요. 입력한 질문은 유지됩니다.');
      openSettings();
      return;
    }
  }
  submitting = true; $('send').disabled = true;
  render(state);
  try {
    const data = await request('/api/chat', {question, error_log: $('error-log').value});
    $('question').value = ''; render(data);
  } catch (error) { toast(error.message); }
  finally { submitting = false; if (state) render(state); }
};
$('repo-form').onsubmit = async event => {
  event.preventDefault(); $('repo-submit').disabled = true; $('repo-error').textContent = '';
  try {
    const data = await request('/api/repos', {kind: repoKind, target: $('repo-target').value});
    render(data); clearErrorLog(); $('repo-dialog').close();
    toast('저장소가 추가됐어요. ' + (!data.settings.has_api_key && !data.settings.demo ? '설정에서 API 키를 연결하세요.' : '질문을 시작해보세요.'));
  } catch (error) { $('repo-error').textContent = error.message; }
  finally { $('repo-submit').disabled = false; }
};
$('settings-form').onsubmit = async event => {
  event.preventDefault(); $('settings-submit').disabled = true; $('settings-error').textContent = '';
  try {
    const data = await request('/api/settings', {api_key: $('api-key').value, github_token: $('github-token').value,
      clear_api_key: $('clear-api-key').checked, clear_github_token: $('clear-github-token').checked,
      model: $('model').value, demo: $('demo').checked});
    render(data); clearErrorLog(); $('settings-dialog').close(); toast('설정을 저장했어요. 새 대화를 시작하세요.');
  } catch (error) { $('settings-error').textContent = error.message; }
  finally { $('settings-submit').disabled = false; }
};
async function poll() {
  if (polling) return;
  polling = true;
  try {
    const data = await request('/api/state');
    try { render(data); }
    catch {
      state = null;
      $('activity').textContent = '화면 버전이 맞지 않거나 화면 갱신 중 오류가 발생했습니다. Ctrl+Shift+R로 새로고침하세요.';
      $('send').disabled = true;
      return;
    }
  }
  catch (error) {
    $('activity').textContent = !serverAvailable ? serverMessage : error.message;
    $('activity').classList.remove('working'); $('send').disabled = true;
    for (const id of ['action-approve','action-cancel','action-verify']) $(id).disabled=true;
    if (!state) toast(error.message);
  } finally { polling = false; setTimeout(poll, state?.busy ? 700 : 2500); }
}
poll();

const policyLabels = {metadata: '메타데이터만', selected: '선택 경로', blocked: '전송 차단'};
function loadPolicy() {
  const repo = state.repos.find(r => r.id === $('policy-repo').value);
  if (!repo) return;
  const p = repo.policy;
  $('policy-mode').value = p.mode;
  $('allow-paths').value = p.allow_paths.join('\n');
  $('exclude-paths').value = p.exclude_paths.join('\n');
  $('allow-diffs').checked = p.allow_diffs;
  $('allow-issue-text').checked = p.allow_issue_text;
  $('allow-review-text').checked = p.allow_review_text;
  $('allow-ci-logs').checked = p.allow_ci_logs;
  $('allow-error-logs').checked = p.allow_error_logs;
  updatePolicyControls();
}
function updatePolicyControls() {
  const selected = $('policy-mode').value === 'selected';
  $('allow-paths').disabled = $('allow-diffs').disabled = $('allow-issue-text').disabled = !selected;
  $('allow-review-text').disabled = $('allow-ci-logs').disabled = $('allow-error-logs').disabled = !selected;
}
$('policy-repo').onchange = loadPolicy;
$('policy-mode').onchange = updatePolicyControls;
$('open-policy').onclick = () => {
  if (!state || state.busy) return;
  if (!state.repos.length) { toast('먼저 저장소를 추가하세요.'); return; }
  $('settings-dialog').close();
  $('policy-repo').replaceChildren();
  for (const repo of state.repos) {
    const option = element('option', '', `${repo.kind === 'local' ? '로컬' : 'GitHub'} · ${repo.label}`);
    option.value = repo.id;
    $('policy-repo').append(option);
  }
  $('policy-error').textContent = '';
  loadPolicy();
  $('policy-dialog').showModal();
};
$('policy-form').onsubmit = async event => {
  event.preventDefault(); $('policy-submit').disabled = true; $('policy-error').textContent = '';
  const lines = id => $(id).value.split('\n').map(x => x.trim()).filter(Boolean);
  try {
    render(await request('/api/policy', {id: $('policy-repo').value, policy: {
      mode: $('policy-mode').value, allow_paths: lines('allow-paths'), exclude_paths: lines('exclude-paths'),
      allow_diffs: $('allow-diffs').checked, allow_issue_text: $('allow-issue-text').checked,
      allow_review_text: $('allow-review-text').checked, allow_ci_logs: $('allow-ci-logs').checked,
      allow_error_logs: $('allow-error-logs').checked
    }}));
    clearErrorLog(); $('policy-dialog').close(); toast('전송 정책을 저장했습니다. 새 대화에 적용됩니다.');
  } catch (error) { $('policy-error').textContent = error.message; }
  finally { $('policy-submit').disabled = false; }
};
$('top-history').onclick = async () => {
  $('history-error').textContent = ''; $('history-detail').hidden = true;
  $('history-list').replaceChildren(); $('history-dialog').showModal();
  try {
    const data = await request('/api/runs');
    for (const run of data.runs) {
      const row = element('button', 'history-row'); row.type = 'button';
      const names = {recent_changes:'최근 커밋 조사',code_inquiry:'코드·구조 조사',compare_repositories:'로컬·GitHub 비교',issues:'이슈 조사',pulls:'PR 조사',working_tree:'미커밋 변경 조사',branches:'브랜치 조사',pr_review:'PR 변경 검토',ci_failure:'CI 실패 분석',error_investigation:'오류 원인 조사'};
      Object.assign(names, {incident_trace:'장애 변경 추적',change_impact:'변경 영향 분석',test_gaps:'테스트 누락 조사'});
      Object.assign(names, {github_issue_create:'이슈 생성 처리안',github_issue_update:'라벨·담당자 처리안',github_pr_comment:'리뷰 의견 처리안',github_ci_rerun:'CI 재실행 처리안'});
      const info = element('span', '', names[run.runbook] || '질문 분류');
      info.append(element('small', '', new Date(run.started).toLocaleString('ko-KR')));
      row.append(info, element('span', 'history-state', run.ended ? run.state : '미종료 · ' + run.state));
      row.onclick = async () => {
        try {
          const detail = await request('/api/runs/' + run.id);
          $('history-json').textContent = JSON.stringify(detail, null, 2);
          $('history-detail').hidden = false; $('history-detail').open = true;
        } catch (error) { $('history-error').textContent = error.message; }
      };
      $('history-list').append(row);
    }
  } catch (error) { $('history-error').textContent = error.message; }
};
function clearErrorLog() {
  $('error-log').value = '';
  updateErrorLogBadge();
}
function updateErrorLogBadge() {
  const count = $('error-log').value.length;
  $('open-error-log').textContent = count ? `오류 로그 ${count}자` : '오류 로그 첨부';
}
$('open-error-log').onclick = () => {
  if (state?.busy) return;
  $('error-log-dialog').showModal();
};
$('error-log').addEventListener('input', updateErrorLogBadge);
$('error-log-dialog').addEventListener('close', updateErrorLogBadge);
$('clear-error-log').onclick = () => { clearErrorLog(); $('error-log-dialog').close(); };
