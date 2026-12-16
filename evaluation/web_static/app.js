const $ = id => document.getElementById(id);
let config, session = null, source = null, state = 'new', pending = null, files = [], streams = new Map(), switching = 0;
const taskViews = new Map();
document.documentElement.dataset.theme=localStorage.getItem('chat-theme')||'dark';
const labels = {new:'准备就绪',running:'团队执行中',waiting:'等待你的回复',idle:'可继续对话',finished:'会话已结束',error:'执行异常',history:'历史会话'};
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
  $('hint').textContent=value==='running'?'正在实时接收团队输出…':'Enter 发送 · Shift + Enter 换行';
}
function message(author,text,kind='assistant') {
  const box=document.createElement('article'); box.className='message '+kind;
  const name=document.createElement('div'); name.className='author'; name.textContent=author;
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
function roster() {
  const scene=config.scenarios.find(s=>s.id===$('scenario').value); $('task').replaceChildren();
  for(const [value,text] of [['all','依次完成全部预设任务'],...scene.tasks.map(t=>[t.id,t.id+' · '+t.prompt.slice(0,48)])]) {const option=new Option(text,value);$('task').add(option);}
}
async function history() {
  const list=await api('/api/sessions'); $('history').replaceChildren();
  for(const item of list) {const button=document.createElement('button');button.className='history-item'+(item.id===session?' active':'');button.textContent=item.id+' · '+(labels[item.status]||item.status);button.onclick=()=>connect(item.id,item.status).catch(e=>notice(e.message));$('history').append(button);}
}
function renderFiles() {
  $('files').replaceChildren();const query=$('filter').value.toLowerCase();
  for(const file of files.filter(f=>f.path.toLowerCase().includes(query))) {
    const box=document.createElement('div');box.className='file';const name=document.createElement('div');name.className='file-title';name.textContent=file.name;
    const path=document.createElement('div');path.className='file-path';path.textContent=file.path+' · '+(file.size/1024).toFixed(1)+' KB';
    const links=document.createElement('div');links.className='file-links';
    for(const [text,url] of [['查看',file.url],['下载',file.url+'?download=1']]) {const link=document.createElement('a');link.textContent=text;link.href=url;link.target='_blank';link.rel='noopener noreferrer';links.append(link);}
    box.append(name,path,links);$('files').append(box);
  }
  $('file-count').textContent=files.length;
  if(!$('files').children.length){const empty=document.createElement('div');empty.className='empty';empty.textContent=files.length?'没有匹配的文件':'任务文件保存后会出现在这里';$('files').append(empty);}
}
async function refreshFiles() {if(!session)return;const id=session;const result=await api('/api/sessions/'+id+'/files');if(id===session){files=result;renderFiles();}}
function question(event) {
  pending=event;$('question').hidden=false;$('question').replaceChildren();
  const prompt=document.createElement('div');prompt.textContent=event.agent_id+' · '+event.text;$('question').append(prompt);
  if(event.kind==='approval') for(const [text,approved] of [['允许执行',true],['拒绝执行',false]]) {const button=document.createElement('button');button.textContent=text;button.className=approved?'':'secondary';button.onclick=()=>answer(approved);$('question').append(button);}
}
function event(data) {
  switch(data.type) {
    case 'created':
      $('title').textContent=data.scenario+(data.mode==='offline'?' · 离线演示':'');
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
      }
      refreshFiles().catch(e=>notice(e.message));break;
    case 'notice':notice(data.text);break;
    case 'idle': pending=null;$('question').hidden=true;status('idle');break;
    case 'error':status('error');notice(data.text);$('question').hidden=true;pending=null;refreshFiles().catch(()=>{});history().catch(()=>{});break;
    case 'finished':status(data.status==='blocked'?'error':'finished');refreshFiles().catch(()=>{});history().catch(()=>{});break;
  }
}
async function connect(id, initial='running') {
  switching++;const version=switching;if(source)source.close();session=id;localStorage.setItem('midtest-session',id);streams.clear();pending=null;$('question').hidden=true;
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
  if(state==='waiting'){if(pending.kind==='approval'){notice('请点击「允许执行」或「拒绝执行」明确选择。');return;}return answer();}
  try {
    if(state==='new') {status('running');const result=await api('/api/sessions',{scenario:$('scenario').value,task:$('task').value,mode:$('mode').value,network:$('network').checked?'on':'off',goal_calls:Number($('goal-calls').value),agent_steps:Number($('agent-steps').value),text});$('input').value='';await connect(result.id);}
    else if(state==='idle'&&text){await api('/api/sessions/'+session+'/command',{type:'task',text});$('input').value='';}
  }catch(error){notice(error.message);if(!session)status('new');}
};
$('input').onkeydown=e=>{if(e.key==='Enter'&&!e.shiftKey&&!e.isComposing){e.preventDefault();if(!$('send').disabled)$('composer').requestSubmit();}};
$('finish').onclick=async()=>{try{await api('/api/sessions/'+session+'/command',{type:'finish'});}catch(error){notice(error.message);}};
$('new').onclick=()=>{switching++;if(source)source.close();source=null;session=null;localStorage.removeItem('midtest-session');pending=null;streams.clear();$('question').hidden=true;$('setup').hidden=false;$('messages').replaceChildren();$('activity').replaceChildren();files=[];renderFiles();notice();status('new');$('title').textContent='和你的团队一起完成任务';history().catch(()=>{});};
$('scenario').onchange=roster;$('filter').oninput=renderFiles;
const themeButton=document.createElement('button');themeButton.type='button';themeButton.className='theme-toggle secondary';
function themeLabel(){themeButton.textContent=document.documentElement.dataset.theme==='dark'?'浅色':'深色';themeButton.setAttribute('aria-label','切换配色主题');}
themeButton.onclick=()=>{document.documentElement.dataset.theme=document.documentElement.dataset.theme==='dark'?'light':'dark';localStorage.setItem('chat-theme',document.documentElement.dataset.theme);themeLabel();};
themeLabel();document.querySelector('header').append(themeButton);
$('mode').onchange=()=>{const demo=$('mode').value==='offline';$('input').disabled=demo;$('input').placeholder=demo?'离线演示将自动执行两个内置文件任务，无需输入。':'输入你的任务，或留空开始所选 Mid Test…';if(demo)$('input').value='';};
(async()=>{try{config=await api('/api/config');for(const s of config.scenarios)$('scenario').add(new Option(s.id,s.id));roster();await history();const previous=localStorage.getItem('midtest-session');if(previous){const sessions=await api('/api/sessions');const found=sessions.find(s=>s.id===previous);if(found)await connect(previous,found.status);}}catch(error){notice(error.message);}})();
setInterval(()=>{if(session)refreshFiles().catch(()=>{});},5000);
