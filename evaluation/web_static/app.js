const $ = id => document.getElementById(id);
let config, session = null, source = null, state = 'new', pending = null, files = [], streams = new Map(), switching = 0;
let templates=[], sessionMembers=new Map();
let generatingDraft=false;
const memberLabels=['负责人','成员 1','成员 2','成员 3'];
const taskViews = new Map();
const fileFolders=new Map();let fileTreeSession=null,fileRenderKey=null,fileTreeQuery='';
document.documentElement.dataset.theme=localStorage.getItem('chat-theme')||'dark';
const labels = {new:'准备就绪',running:'团队执行中',waiting:'等待你的回复',idle:'可继续对话',finished:'会话已归档',error:'执行异常',history:'历史会话'};
async function api(path, data) {
  const response = await fetch(path, data === undefined ? {} : {method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(data)});
  const value = await response.json();
  if (!response.ok) throw new Error(value.error || '请求失败');
  return value;
}
function notice(text='') { $('notice').textContent=text; $('notice').hidden=!text; }
function status(value) {
  state=value; $('status').textContent=labels[value] || value;
  $('send').disabled=['running','finished','error','history'].includes(value);
  $('send').textContent=value==='new'?'开始任务':value==='waiting'?'回复团队':'发送消息';
  $('input').disabled=['finished','error','history'].includes(value)||(value==='new'&&$('mode').value==='offline');
  $('finish').hidden=value!=='idle';
  $('hint').textContent=value==='running'?'正在实时接收团队输出…':value==='finished'?'会话已归档，可查看记录或新建会话':value==='history'?'历史会话仅供回看，可新建会话继续工作':'Enter 发送 · Shift + Enter 换行';
}
function message(author,text,kind='assistant') {
  const box=document.createElement('article'); box.className='message '+kind;
  const name=document.createElement('div'); name.className='author'; name.textContent=memberName(author);
  const content=document.createElement('div'); content.className='text';
  box.append(name,content); $('messages').append(box);
  const view={box,content,kind,rawText:'',timer:null};setMessage(view,text);return view;
}
function setMessage(view,raw,streaming=false) {
  view.rawText=raw;
  if(view.kind!=='assistant'&&!view.kind.includes('assistant')){view.content.textContent=raw;return;}
  const open=view.content.querySelector('.full-response')?.open;
  view.content.replaceChildren();
  const marker=raw.indexOf('\n\n程序交付摘要');
  const body=marker>=0?raw.slice(0,marker):raw;
  const primary=document.createElement('div');
  ChatMarkdown.render(primary,streaming?body:ChatMarkdown.brief(body));view.content.append(primary);
  if(!streaming&&body.length>850) {
    const details=document.createElement('details');details.className='full-response';details.open=Boolean(open);
    const summary=document.createElement('summary');summary.textContent='展开完整回复';
    const full=document.createElement('div');ChatMarkdown.render(full,body);details.append(summary,full);view.content.append(details);
    if(/unverified|not verified|not checked|limitations|未核实|未验证|未完成|失败/i.test(body)) {
      const note=document.createElement('p');note.className='response-caveat';note.textContent='完整回复中包含检查或限制说明，请展开查看。';view.content.append(note);
    }
  }
  if(marker>=0) {
    const detail=raw.slice(marker+2),statusLine=detail.split('\n')[1]||'';
    const note=document.createElement('p');note.className='delivery-status';note.textContent=statusLine;view.content.append(note);
    const failed=detail.split('\n').find(line=>/^工具检查：/.test(line)&&!/失败 0 次/.test(line));
    if(failed){const p=document.createElement('p');p.className='response-caveat';p.textContent=failed;view.content.append(p);}
    const details=document.createElement('details'),summary=document.createElement('summary'),content=document.createElement('div');
    summary.textContent='文件与检查记录';ChatMarkdown.render(content,detail);details.append(summary,content);view.content.append(details);
  }
}
function flushStream(stream,final=false) {
  if(!stream?.view)return;clearTimeout(stream.view.timer);stream.view.timer=null;
  setMessage(stream.view,stream.view.rawText,!final);
}
function activity(text) { const line=document.createElement('div');line.textContent=text;$('activity').append(line);if($('activity').children.length>120)$('activity').firstChild.remove(); }
function memberName(id){return sessionMembers.get(id)||id;}
function formatElapsed(ms) {
  if(ms<1000)return (ms/1000).toFixed(1)+' 秒';
  const seconds=Math.round(ms/1000),hours=Math.floor(seconds/3600),minutes=Math.floor(seconds%3600/60),rest=seconds%60;
  return (hours?hours+' 小时 ':'')+(minutes?minutes+' 分 ':'')+rest+' 秒';
}
function taskTiming(view,total,execution) {
  const hasTotal=typeof total==='number'&&Number.isFinite(total)&&total>=0;
  const hasExecution=typeof execution==='number'&&Number.isFinite(execution)&&execution>=0;
  if(!view.timing){view.timing=document.createElement('small');view.timing.className='task-timing';view.box.append(view.timing);}
  view.timing.textContent=hasTotal?'本次总耗时 '+formatElapsed(total):hasExecution?'执行耗时 '+formatElapsed(execution)+'（旧记录未保存完整总耗时）':'总耗时未记录';
  view.timing.title=hasTotal?'从本次提交到任务记录返回，包含人工等待、评审和记忆整理；预设后续任务从开始执行计时。':'';
}
function rolePreview(target,members=[]) {
  target.replaceChildren();members.forEach((m,i)=>{const card=document.createElement('section'),title=document.createElement('strong'),prompt=document.createElement('p');title.textContent=(memberLabels[i]||m.id)+' · '+m.title;prompt.textContent=m.prompt||'';card.append(title,prompt);target.append(card);});
}
function selectedTeam(){const value=$('team').value;return value.startsWith('custom:')?templates.find(t=>t.template_id===value.slice(7)):config?.scenarios.find(s=>s.id===value.slice(7));}
function teamChoices(selected=$('team').value){
  $('team').replaceChildren();
  for(const s of config.scenarios)$('team').add(new Option(s.name||s.id,'preset:'+s.id));
  for(const t of templates)$('team').add(new Option(t.name,'custom:'+t.template_id));
  $('team').add(new Option('＋ 新建自定义四人团队','new'));
  if([...$('team').options].some(o=>o.value===selected))$('team').value=selected;
  chooseTeam();
}
function chooseTeam(){
  const editing=$('team').value==='new';$('custom-editor').hidden=!editing;$('team-preview').hidden=editing;
  const team=selectedTeam();rolePreview($('team-preview').querySelector('.role-preview'),team?.members);
  if(team){const button=document.createElement('button');button.type='button';button.className='secondary';button.textContent='修改角色并另存为新团队';button.onclick=()=>{
    if(team.members.length!==4){notice('此团队不是四角色配置，请选择新建团队。');return;}
    $('team').value='new';$('team-name').value=team.name||'';team.members.forEach((m,i)=>{$('role-title-'+i).value=m.title;$('role-prompt-'+i).value=m.prompt||'';});chooseTeam();
  };$('team-preview').querySelector('.role-preview').append(button);}
  updateEntry();
}
function updateEntry(){
  const offline=$('mode').value==='offline';if(state==='new')$('input').disabled=offline;
  $('advanced').querySelector('summary').textContent=offline?'高级设置 · 离线演示':'高级设置 · 真实模型 / Docker';
  $('input').placeholder=offline?'离线演示仅执行内置读写流程，不处理输入任务。':'输入要完成的任务…';
}
function checkedText(value,label,max,optional=false){if(optional&&!value.trim())return '';if(!value.trim()||Array.from(value).length>max)throw new Error(label+'必须为 1–'+max+' 字符的非空文本');return value;}
function editorData(){return {name:checkedText($('team-name').value,'团队名称',80,true),members:memberLabels.map((_,i)=>({title:checkedText($('role-title-'+i).value,'角色名称',60),prompt:checkedText($('role-prompt-'+i).value,'职责说明',2000)}))};}
function checkedDraft(data){
  const object=value=>value!==null&&typeof value==='object'&&!Array.isArray(value);
  if(!object(data)||Object.keys(data).some(k=>!['name','members'].includes(k))||!Array.isArray(data.members)||data.members.length!==4)throw new Error('生成失败，请重试或手动填写。');
  return {name:checkedText(typeof data.name==='string'?data.name:'','团队名称',80),members:data.members.map(m=>{
    if(!object(m)||Object.keys(m).some(k=>!['title','prompt'].includes(k)))throw new Error('生成失败，请重试或手动填写。');
    return {title:checkedText(typeof m.title==='string'?m.title:'','角色名称',60),prompt:checkedText(typeof m.prompt==='string'?m.prompt:'','职责说明',2000)};
  })};
}
async function generateTeam(){
  if(generatingDraft)return;
  const note=$('draft-status');note.hidden=false;note.dataset.state='error';
  let prompt;
  try{prompt=checkedText($('team-request').value.trim(),'团队需求',4000);}catch(error){note.textContent=error.message;return;}
  if(state!=='new'||$('team').value!=='new'){note.textContent='请在新建自定义团队中生成角色。';return;}
  if($('mode').value==='offline'){note.textContent='离线演示不调用模型，请切换到真实模型，或手动填写角色。';return;}
  const populated=$('team-name').value.trim()||memberLabels.some((_,i)=>$('role-title-'+i).value.trim()||$('role-prompt-'+i).value.trim());
  if(populated&&!window.confirm('将替换当前角色草稿。是否继续生成？')){note.hidden=true;return;}
  generatingDraft=true;note.dataset.state='loading';note.textContent='正在生成角色……';
  const controls=[...document.querySelectorAll('#setup input,#setup textarea,#setup select,#setup button,#history button'),$('new'),$('send')];
  const previous=controls.map(control=>[control,control.disabled]);controls.forEach(control=>control.disabled=true);
  $('generate-team').textContent='正在生成角色……';
  try{
    const draft=checkedDraft(await api('/api/team-draft',{prompt})); // Validate all four before changing any field.
    $('team-name').value=draft.name;draft.members.forEach((m,i)=>{$('role-title-'+i).value=m.title;$('role-prompt-'+i).value=m.prompt;});
    note.dataset.state='ready';note.textContent='四个角色草稿已生成。请检查或修改，再保存团队或开始任务。';
  }catch(error){note.dataset.state='error';note.textContent=error.message||'生成失败，请重试或手动填写。';}
  finally{generatingDraft=false;previous.forEach(([control,disabled])=>control.disabled=disabled);$('generate-team').textContent='生成四个角色';}
}
async function saveTeam(){
  if(generatingDraft)throw new Error('请等待角色生成完成');
  const data=editorData(),button=$('save-team');button.disabled=true;
  try{const saved=await api('/api/team-templates',data);templates=await api('/api/team-templates');teamChoices('custom:'+saved.template_id);notice('团队已保存；修改角色会另存为新团队。');return saved;}finally{button.disabled=false;}
}
async function initialRequest(taskText){
  const options={mode:$('mode').value,network:$('network').checked?'on':'off',goal_calls:Number($('goal-calls').value),agent_steps:Number($('agent-steps').value)};
  if(options.mode==='offline'){
    if($('team').value==='new'||$('team').value.startsWith('custom:'))throw new Error('离线演示仅支持内置流程，不能执行自定义团队。');
    return options;
  }
  checkedText(taskText,'任务正文',20000);
  const acceptance=$('acceptance').value.split(/\r?\n/).map(s=>s.trim()).filter(Boolean);
  if(acceptance.length>20)throw new Error('验收要求最多 20 项');acceptance.forEach(s=>checkedText(s,'验收要求',2000));
  if($('team').value==='new')await saveTeam();
  const value=$('team').value;
  return {...options,text:taskText,acceptance_criteria:acceptance,team_source:value.startsWith('custom:')?'custom':'preset',...(value.startsWith('custom:')?{team_template_id:value.slice(7)}:{scenario:value.slice(7)})};
}
async function history() {
  const list=await api('/api/sessions'); $('history').replaceChildren();
  for(const item of list) {const button=document.createElement('button');button.className='history-item'+(item.id===session?' active':'');button.textContent=item.id+' · '+(labels[item.status]||item.status);button.onclick=()=>connect(item.id,item.status).catch(e=>notice(e.message));$('history').append(button);}
}
function renderFiles() {
  const query=$('filter').value.trim().toLocaleLowerCase();
  const switched=fileTreeSession!==session;
  if(switched){fileFolders.clear();fileTreeSession=session;fileRenderKey=null;}
  const key=JSON.stringify([session,query,files]);
  if(key===fileRenderKey)return; // Polling must not steal keyboard focus or reset open folders.
  if(!switched&&!fileTreeQuery)for(const folder of $('files').querySelectorAll('.file-folder'))fileFolders.set(folder.dataset.path,folder.open);
  fileTreeQuery=query;
  fileRenderKey=key;$('files').replaceChildren();
  const root={folders:new Map(),files:[]};
  for(const file of files.filter(f=>(f.path+'\n'+f.name).toLocaleLowerCase().includes(query))) {
    const parts=file.path.split('/').filter(Boolean);parts.pop();let node=root;
    for(const part of parts){if(!node.folders.has(part))node.folders.set(part,{folders:new Map(),files:[]});node=node.folders.get(part);}
    node.files.push(file);
  }
  function branch(node,path='') {
    const list=document.createElement('ul');list.className='file-tree';
    const compare=(a,b)=>a.localeCompare(b,'zh-CN',{numeric:true,sensitivity:'base'});
    for(const [name,child] of [...node.folders].sort((a,b)=>compare(a[0],b[0]))) {
      const full=path?path+'/'+name:name,item=document.createElement('li'),folder=document.createElement('details'),summary=document.createElement('summary'),label=document.createElement('span');
      folder.className='file-folder';folder.dataset.path=full;folder.open=Boolean(query)||fileFolders.get(full)===true;
      label.className='folder-name';label.textContent=name;summary.title=full;summary.append(label);
      folder.addEventListener('toggle',()=>{if(!query&&folder.isConnected)fileFolders.set(full,folder.open);});
      folder.append(summary,branch(child,full));item.append(folder);list.append(item);
    }
    for(const file of [...node.files].sort((a,b)=>compare(a.name,b.name))) {
      const item=document.createElement('li'),row=document.createElement('div'),name=document.createElement('a'),links=document.createElement('div');
      row.className='tree-file';row.dataset.path=file.path;name.className='file-name';name.textContent=file.name;name.title=file.path;name.href=file.url;name.target='_blank';name.rel='noopener noreferrer';
      links.className='file-links';
      for(const [text,url] of [['查看',file.url],['下载',file.url+'?download=1']]){const link=document.createElement('a');link.textContent=text;link.href=url;link.target='_blank';link.rel='noopener noreferrer';link.setAttribute('aria-label',text+' '+file.name);links.append(link);}
      row.append(name,links);item.append(row);list.append(item);
    }
    return list;
  }
  if(root.folders.size||root.files.length)$('files').append(branch(root));
  $('file-count').textContent=files.length;
  if(!$('files').children.length){const empty=document.createElement('div');empty.className='empty';empty.textContent=files.length?'没有匹配的文件':'任务文件保存后会出现在这里';$('files').append(empty);}
}
async function refreshFiles() {if(!session)return;const id=session;const result=await api('/api/sessions/'+id+'/files');if(id===session){files=result;renderFiles();}}
function question(event) {
  pending=event;$('question').hidden=false;$('question').replaceChildren();
  const prompt=document.createElement('div');prompt.textContent=memberName(event.agent_id)+' · '+event.text;$('question').append(prompt);
  if(event.kind==='approval') for(const [text,approved] of [['允许执行',true],['拒绝执行',false]]) {const button=document.createElement('button');button.textContent=text;button.className=approved?'':'secondary';button.onclick=()=>answer(approved);$('question').append(button);}
}
function event(data) {
  switch(data.type) {
    case 'created':
      sessionMembers=new Map((data.team?.members||[]).map((m,i)=>[m.id,(memberLabels[i]||m.id)+' · '+m.title]));
      $('title').textContent=(data.team?.name||data.scenario)+(data.mode==='offline'?' · 离线演示':'');
      $('session-team').hidden=!data.team;rolePreview($('session-team').querySelector('.role-preview'),data.team?.members);
      $('session-team').querySelector('.muted').textContent=data.team?.memory_policy==='session_namespace'?'本次角色已固定 · 会话级记忆隔离 · 跨会话经验复用暂未启用':'角色按创建时快照显示';
      for(const task of data.tasks) message('你 · '+task.id,task.prompt,'user');break;
    case 'stream_start': streams.set(data.stream_id,{agent:data.agent_id,view:null});break;
    case 'delta': {
      let stream=streams.get(data.stream_id);if(!stream){stream={agent:data.agent_id,view:null};streams.set(data.stream_id,stream);}
      if(!stream.view)stream.view=message(data.agent_id,'','assistant stream');
      stream.view.rawText+=data.text;
      if(!stream.view.timer)stream.view.timer=setTimeout(()=>flushStream(stream),80);break;
    }
    case 'stream_end': {const stream=streams.get(data.stream_id);if(stream?.view){flushStream(stream,true);stream.view.box.classList.remove('stream');}break;}
    case 'stream_error': {const stream=streams.get(data.stream_id);if(stream?.view){stream.view.rawText+='\n[流中断；本段不作为最终结果]';flushStream(stream,true);stream.view.box.classList.add('failed');}break;}
    case 'message':
      if(data.speaker!=='human') {
        const match=[...streams.values()].reverse().find(s=>s.agent===data.speaker&&s.view&&s.view.rawText===data.text);
        if(match)flushStream(match,true);
        if(!match) {
          const extended=[...streams.values()].reverse().find(s=>s.agent===data.speaker&&s.view&&data.text.startsWith(s.view.rawText+'\n\n程序交付摘要'));
          if(extended){clearTimeout(extended.view.timer);setMessage(extended.view,data.text);}else message(data.speaker,data.text);
        }
      }break;
    case 'trace':
      if(data.event==='model_request')activity(data.agent_id+' 正在生成回复 · 第 '+data.step+' 步');
      if(data.event==='task_start')activity(data.agent_id+' 开始 '+data.kind);
      if(data.event==='task_finish')activity(data.agent_id+' 执行结束 · '+data.stop_reason);
      if(data.event==='goal_recovery')activity(data.agent_id+' 正在原任务内自动补做 · 第 '+data.budget.recovery_rounds_used+' 轮');
      if(data.event==='model_request'&&data.final_response_retry)activity(data.agent_id+' 最终回复为空，正在进行唯一一次无工具补答');
      break;
    case 'runtime': if(data.kind==='tool')activity(data.agent_id+' · '+data.name+' · '+(data.ok?'完成':data.error_type));break;
    case 'question': question(data);status('waiting');break;
    case 'submitted':
      pending=null;$('question').hidden=true;status('running');if(data.text)message('你',data.text,'user');break;
    case 'task_complete':
      for(const row of data.records.filter(r=>r.kind==='goal')) {
        const acceptance={passed:'通过',failed:'未通过',unjudged:'未评定',error:'评审错误'}[row.acceptance_status]||row.acceptance_status;
        const text=(row.execution_ok?'执行正常结束':'部分交付／未完成')+' · 验收：'+acceptance;
        if(taskViews.has(row.task_id))taskViews.get(row.task_id).content.textContent=text;
        else taskViews.set(row.task_id,message('任务记录',text,'system'));
        taskTiming(taskViews.get(row.task_id),data.total_elapsed_ms,row.wall_ms);
      }
      refreshFiles().catch(e=>notice(e.message));break;
    case 'notice':notice(data.text);break;
    case 'idle': pending=null;$('question').hidden=true;status('idle');break;
    case 'error':
      if(typeof data.total_elapsed_ms==='number')taskTiming(message('任务记录','执行异常','system'),data.total_elapsed_ms);
      status('error');notice(data.text);$('question').hidden=true;pending=null;refreshFiles().catch(()=>{});history().catch(()=>{});break;
    case 'finished':status(data.status==='blocked'?'error':'finished');refreshFiles().catch(()=>{});history().catch(()=>{});break;
  }
}
async function connect(id, initial='running') {
  switching++;const version=switching;if(source)source.close();session=id;localStorage.setItem('midtest-session',id);streams.clear();sessionMembers.clear();$('session-team').hidden=true;pending=null;$('question').hidden=true;
  $('setup').hidden=true;$('messages').replaceChildren();$('activity').replaceChildren();taskViews.clear();notice();status(initial);
  await refreshFiles();if(version!==switching)return;
  source=new EventSource('/api/sessions/'+id+'/events');
  source.onmessage=message=>{if(version!==switching)return;const nearBottom=window.innerHeight+window.scrollY>=document.documentElement.scrollHeight-200;try{event(JSON.parse(message.data));if(nearBottom)window.scrollTo(0,document.documentElement.scrollHeight);}catch(error){notice(error.message);}};
  source.addEventListener('closed',()=>{if(version!==switching)return;source.close();if(initial==='history')status('history');});
  source.onerror=()=>{if(version===switching)notice('连接暂时中断，正在重连；任务仍在后台继续。');};
  source.onopen=()=>notice();history().catch(e=>notice(e.message));
}
async function answer(approved) {
  if(!pending)return;const input=$('input');
  try {await api('/api/sessions/'+session+'/command',{type:'answer',request_id:pending.request_id,text:input.value,approved});input.value='';notice();}catch(e){notice(e.message);}
}
$('composer').onsubmit=async e=>{
  e.preventDefault();notice();const text=$('input').value.trim();
  if(generatingDraft)return;
  if(state==='waiting'){if(pending.kind==='approval'){notice('请点击「允许执行」或「拒绝执行」明确选择。');return;}return answer();}
  try {
    if(state==='new') {$('send').disabled=true;const request=await initialRequest(text);status('running');const result=await api('/api/sessions',request);$('input').value='';await connect(result.id);}
    else if(state==='idle'&&text){await api('/api/sessions/'+session+'/command',{type:'task',text});$('input').value='';}
  }catch(error){notice(error.message);if(!session)status('new');}
};
$('input').onkeydown=e=>{if(e.key==='Enter'&&!e.shiftKey&&!e.isComposing){e.preventDefault();if(!$('send').disabled)$('composer').requestSubmit();}};
$('finish').onclick=async()=>{try{await api('/api/sessions/'+session+'/command',{type:'finish'});}catch(error){notice(error.message);}};
$('new').onclick=()=>{switching++;if(source)source.close();source=null;session=null;localStorage.removeItem('midtest-session');pending=null;streams.clear();sessionMembers.clear();$('session-team').hidden=true;$('question').hidden=true;$('setup').hidden=false;$('messages').replaceChildren();$('activity').replaceChildren();files=[];renderFiles();notice();status('new');updateEntry();$('title').textContent='和你的团队一起完成任务';history().catch(()=>{});};
$('filter').oninput=renderFiles;
$('team').onchange=chooseTeam;
$('save-team').onclick=()=>saveTeam().catch(e=>notice(e.message));
$('generate-team').onclick=generateTeam;
memberLabels.forEach((label,i)=>{const card=document.createElement('section'),title=document.createElement('strong'),a=document.createElement('label'),b=document.createElement('label'),name=document.createElement('input'),prompt=document.createElement('textarea');card.className='role-card';title.textContent=label;name.id='role-title-'+i;name.type='text';prompt.id='role-prompt-'+i;prompt.rows=3;a.textContent='角色名称';a.append(name);b.textContent='职责说明';b.append(prompt);card.append(title,a,b);if(i===0){const p=document.createElement('p');p.className='muted';p.textContent='理解需求、分配工作、整合结果并最终交付。';card.append(p);}$('role-cards').append(card);});
const themeButton=document.createElement('button');themeButton.type='button';themeButton.className='theme-toggle secondary';
function themeLabel(){themeButton.textContent=document.documentElement.dataset.theme==='dark'?'浅色':'深色';themeButton.setAttribute('aria-label','切换配色主题');}
themeButton.onclick=()=>{document.documentElement.dataset.theme=document.documentElement.dataset.theme==='dark'?'light':'dark';localStorage.setItem('chat-theme',document.documentElement.dataset.theme);themeLabel();};
themeLabel();document.querySelector('header').append(themeButton);
$('mode').onchange=()=>{if($('mode').value==='offline')$('input').value='';updateEntry();};
(async()=>{try{config=await api('/api/config');templates=await api('/api/team-templates');teamChoices();await history();const previous=localStorage.getItem('midtest-session');if(previous){const sessions=await api('/api/sessions');const found=sessions.find(s=>s.id===previous);if(found)await connect(previous,found.status);}}catch(error){notice(error.message);}})();
setInterval(()=>{if(session)refreshFiles().catch(()=>{});},5000);
