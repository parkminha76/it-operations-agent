'use strict';
// Execute the real UI handlers in a DOM test double; no browser or network is used.
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const html = fs.readFileSync('web/index.html', 'utf8');
const source = fs.readFileSync('web/app.js', 'utf8');
const ids = [...html.matchAll(/\bid="([^"]+)"/g)].map(x => x[1]);
class Element {
  constructor() {
    this.value = ''; this.children = []; this.disabled = false; this.checked = false;
    this.listeners = {}; this.dataset = {}; this.textContent = ''; this.modal = false;
    this.classList = {add(){}, remove(){}, toggle(){}};
  }
  append(...nodes) { this.children.push(...nodes); }
  replaceChildren(...nodes) { this.children = nodes; }
  setAttribute(name, value) { this[name] = value; }
  addEventListener(name, callback) { this.listeners[name] = callback; }
  focus() {}
  showModal() { this.modal = true; }
  close() { this.modal = false; this.listeners.close?.(); }
  get lastElementChild() { return this.children.at(-1); }
}
const fixture = ({selected=true, key=true, demo=false, busy=false, version=3}={}) => ({
  ui_version:version, repos:selected ? [{id:'one',kind:'local',label:'project',target:'project',selected:true,policy:{mode:'metadata'}}] : [],
  settings:{demo,has_api_key:key,has_github_token:false,model:'test-model'}, messages:[],busy,progress:'조사 중',cwd:'project'
});
async function mount(data) {
  const elements = Object.fromEntries(ids.map(id => [id,new Element()]));
  const posts = [];
  let snapshot = data, offline = false, expired = false, postGate = null;
  const context = vm.createContext({
    document:{getElementById:id=>elements[id] || null,querySelector:()=>({content:'test-session'}),querySelectorAll:()=>[],
      createElement:()=>new Element(),createElementNS:()=>new Element(),createTextNode:text=>({textContent:text})},
    window:{innerWidth:1024},setTimeout:()=>1,clearTimeout:()=>{},
    fetch:async (path, options) => {
      if (offline) throw new Error('offline');
      if (expired) return {ok:false,status:403,json:async()=>({error:'페이지를 새로고침하세요'})};
      if (options.method==='POST') {
        posts.push({path,body:JSON.parse(options.body)});
        if (postGate) await postGate;
      }
      return {ok:true,status:200,json:async()=>JSON.parse(JSON.stringify(snapshot))};
    }
  });
  vm.runInContext(source,context);
  await new Promise(setImmediate);
  const input = text => { elements.question.value=text; elements.question.listeners.input(); };
  return {elements,posts,context,input,send:()=>elements['chat-form'].onsubmit({preventDefault(){}}),
    setOffline:value=>{offline=value;},setExpired:value=>{expired=value;},setState:value=>{snapshot=value;},
    pausePost:()=>{let release;postGate=new Promise(resolve=>{release=resolve;});return release;}};
}
(async () => {
  let ui = await mount(fixture());
  assert.equal(ui.elements.send.disabled,true,'empty input stays disabled');
  ui.input('최근 커밋?');
  assert.equal(ui.elements.send.disabled,false,'configured chat enables on input');
  ui.elements['error-log'].value='attached evidence';
  await ui.send();
  assert.equal(ui.posts.length,1);
  assert.equal(ui.posts[0].path,'/api/chat');
  assert.equal(ui.posts[0].body.question,'최근 커밋?');
  assert.equal(ui.posts[0].body.error_log,'attached evidence');
  assert.equal(ui.elements.question.value,'');

  ui = await mount(fixture({selected:false,key:false}));
  ui.input('질문 유지');
  assert.equal(ui.elements.send.disabled,false,'missing setup should open guidance rather than silently disable');
  await ui.send();
  assert.equal(ui.elements['repo-dialog'].modal,true);
  assert.equal(ui.elements.question.value,'질문 유지');
  assert.equal(ui.posts.length,0,'no API request without a repository');

  ui = await mount(fixture({key:false}));
  ui.input('키 없이 질문');
  await ui.send();
  assert.equal(ui.elements['settings-dialog'].modal,true);
  assert.equal(ui.posts.length,0,'no API call without a key or demo');
  assert.match(ui.elements.activity.textContent,/API 키/);

  ui = await mount(fixture({selected:false,key:false,demo:true}));
  ui.input('데모 질문'); await ui.send();
  assert.equal(ui.posts.length,1,'demo does not need a real repository or key');

  ui = await mount(fixture({busy:true}));
  ui.input('중복 전송');
  assert.equal(ui.elements.send.disabled,true);
  await ui.send(); assert.equal(ui.posts.length,0);
  assert.match(ui.elements.activity.textContent,/조사 중/);

  ui = await mount(fixture());
  ui.input('연결 끊김'); ui.setOffline(true);
  await ui.context.poll();
  ui.input('입력해도 연결 끊김');
  assert.equal(ui.elements.send.disabled,true,'typing cannot re-enable sending while offline');
  assert.match(ui.elements.activity.textContent,/서버/);
  ui.setOffline(false); await ui.context.poll();
  assert.equal(ui.elements.send.disabled,false,'sending recovers after reconnect');

  ui = await mount(fixture());
  ui.input('실패해도 남길 질문'); ui.setOffline(true);
  await ui.send();
  assert.equal(ui.elements.question.value,'실패해도 남길 질문');
  assert.equal(ui.elements.send.disabled,true);

  ui = await mount(fixture());
  ui.input('만료 세션'); ui.setExpired(true); await ui.context.poll();
  ui.input('다시 입력');
  assert.equal(ui.elements.send.disabled,true);
  assert.match(ui.elements.activity.textContent,/만료/);

  ui = await mount(fixture());
  ui.input('중복 클릭 방지');
  const release = ui.pausePost();
  const firstSend = ui.send();
  await new Promise(setImmediate);
  assert.equal(ui.elements.send.disabled,true);
  assert.match(ui.elements.activity.textContent,/전송하는 중/);
  await ui.send(); assert.equal(ui.posts.length,1);
  release(); await firstSend;

  // Explicitly simulate a snapshot from a pre-versioned Python server.
  const old = fixture(); delete old.ui_version; ui = await mount(old);
  ui.input('구버전 서버');
  assert.equal(ui.elements.send.disabled,true);
  assert.match(ui.elements.activity.textContent,/구버전 서버/);
  assert.equal(ui.posts.length,0);

  const proposal={id:'proposal-one',digest:'frozen-digest',kind:'github_issue_create',name:'이슈 생성',repository:'demo/project',
    state:'prepared',expires_at:'2027-01-01T00:00:00Z',demo:true,result:'승인 전 변경 없음',baseline:{repository_id:1},
    params:{title:'검토할 제목',body:'<script>never execute</script>',labels:['bug'],assignees:['demo-user']}};
  let data=fixture(); data.action=proposal;
  ui=await mount(data);
  assert.equal(ui.elements['action-card'].hidden,false);
  assert.match(ui.elements['action-details'].textContent,/<script>never execute<\/script>/,'draft is plain text');
  ui.input('승인해줘');
  assert.equal(ui.elements.send.disabled,true,'chat cannot approve or replace a pending action');
  await ui.send(); assert.equal(ui.posts.length,0);
  const unblock=ui.pausePost();
  const approving=ui.elements['action-approve'].onclick();
  await new Promise(setImmediate);
  assert.equal(ui.elements['action-approve'].disabled,true);
  await ui.elements['action-approve'].onclick();
  assert.equal(ui.posts.length,1,'double approval sends once');
  assert.equal(ui.posts[0].path,'/api/actions/approve');
  assert.deepEqual(ui.posts[0].body,{id:'proposal-one',digest:'frozen-digest'},'approval never resends editable payload');
  unblock(); await approving;

  ui=await mount(data);
  await ui.elements['action-cancel'].onclick();
  assert.equal(ui.posts[0].path,'/api/actions/cancel');
  data=fixture(); data.action={...proposal,state:'submitted',kind:'github_ci_rerun',params:{...proposal.params,run_id:123,failed_only:true},baseline:{head_sha:'a'.repeat(40),attempt:1}};
  ui=await mount(data);
  assert.equal(ui.elements['action-approve'].hidden,true);
  assert.equal(ui.elements['action-verify'].hidden,false);
  await ui.elements['action-verify'].onclick();
  assert.equal(ui.posts[0].path,'/api/actions/verify','checking results never repeats approval');
  data=fixture(); data.action=proposal; ui=await mount(data);
  ui.setOffline(true); await ui.context.poll();
  assert.equal(ui.elements['action-approve'].disabled,true,'offline state disables approval');
  await ui.elements['action-approve'].onclick();
  assert.equal(ui.posts.length,0);
  ui=await mount(fixture());
  ui.elements['open-help'].onclick();
  assert.equal(ui.elements['help-dialog'].modal,true);
  assert.equal(ui.elements['help-read-list'].children.length,13);
  assert.equal(ui.elements['help-write-list'].children.length,4);
  const taskIds=JSON.parse(vm.runInContext('JSON.stringify(supportedTasks.map(task=>task[0]))',ui.context));
  assert.deepEqual(taskIds.sort(),Object.keys(JSON.parse(fs.readFileSync('runbook.json','utf8')).runbooks).sort(),
    'help must cover every current runbook exactly once');
  let example=ui.elements['help-read-list'].children[1].lastElementChild;
  const expectedQuestion=example.textContent;
  example.onclick();
  assert.equal(ui.elements['help-dialog'].modal,false);
  assert.equal(ui.elements.question.value,expectedQuestion);
  assert.equal(ui.elements.send.disabled,false);
  assert.equal(ui.posts.length,0,'choosing an example never sends a question');

  ui.elements['open-help'].onclick();
  ui.elements['help-write-list'].children[0].lastElementChild.onclick();
  assert.match(ui.elements.question.value,/이슈/);
  assert.equal(ui.posts.length,0,'write examples never prepare or approve a GitHub action automatically');

  ui=await mount(fixture({busy:true}));
  ui.elements.question.value='기존 질문';
  ui.elements['open-help'].onclick();
  example=ui.elements['help-read-list'].children[0].lastElementChild;
  assert.equal(example.disabled,true);
  example.onclick();
  assert.equal(ui.elements.question.value,'기존 질문');
  assert.equal(ui.elements['help-dialog'].modal,true);
  assert.equal(ui.posts.length,0);
  console.log('Chat UI regression checks: 17 scenarios passed');
})().catch(error=>{console.error(error);process.exitCode=1;});
