"use strict";
(() => {
  const a=window.GPTAgent,w=window.GPTWorkspace,$=id=>document.getElementById(id);
  let projects=[],assignments={},pending=new Map(),selected=null,chats=[],activeId=null,busy=new Set(),loading=null,signature='',navSignature='',assignmentRevision=0;
  try{selected=JSON.parse(localStorage.getItem('gpt-local.project-view.v1')||'null');}catch{}
  const section=document.createElement('section');section.className='project-navigation';
  section.innerHTML='<div class="project-navigation-heading"><span>프로젝트</span><button id="project-create" aria-label="프로젝트 만들기">＋</button></div><nav id="project-list" aria-label="프로젝트 목록"></nav><button id="project-all" class="project-all">전체 대화</button>';
  $('new-chat').after(section);
  const home=document.createElement('section');home.id='project-home';home.hidden=true;
  home.innerHTML='<div class="project-home-heading"><h1 id="project-home-title"></h1><button id="project-edit">설정</button></div><p id="project-home-description"></p><code id="project-home-root"></code><div class="project-home-actions"><button id="project-new-chat" class="primary-button">새 채팅</button><button id="project-files">파일</button><button id="project-add-chats">채팅 가져오기</button></div><div id="project-home-chats"></div>';
  $('welcome').after(home);
  const pill=document.createElement('button');pill.id='chat-project';pill.className='chat-project';pill.hidden=true;document.querySelector('.topbar-left').append(pill);
  const modal=document.createElement('dialog');modal.id='project-settings';modal.className='project-settings settings-surface';
  modal.innerHTML='<form id="project-form"><div class="dialog-heading"><h2 id="project-form-title">프로젝트 만들기</h2><button id="project-form-close" type="button" class="icon-button" aria-label="프로젝트 설정 닫기">×</button></div>'+
    '<label>이름<input id="project-name" required maxlength="120" autocomplete="off"></label><label>설명<textarea id="project-description" rows="2" maxlength="2000"></textarea></label>'+
    '<label id="project-folder-choice" class="setting-field">작업 폴더<select id="project-folder-method"><option value="new">새 전용 폴더 만들기</option><option value="existing">기존 폴더 사용</option></select></label><label id="project-root-row" class="setting-field">폴더 경로<input id="project-root" placeholder="서버의 절대 경로" autocomplete="off"></label><label>공통 지침<textarea id="project-instructions" rows="6" maxlength="12000" placeholder="모든 채팅에 적용할 목표·작업 규칙"></textarea></label>'+
    '<p id="project-settings-note" class="field-hint"></p><p id="project-settings-error" class="settings-error" hidden role="alert"></p><button class="primary-button" id="project-submit" type="submit">만들기</button></form>';
  document.body.append(modal);let editing=null;
  const move=document.createElement('dialog');move.id='project-move-dialog';move.className='project-settings';
  move.innerHTML='<form id="project-move-form"><div class="dialog-heading"><h2>프로젝트로 이동</h2><button id="project-move-close" type="button" class="icon-button" aria-label="대화 이동 닫기">×</button></div><p id="project-move-title"></p><label>프로젝트<select id="project-move-target"></select></label><p class="field-hint">다음 작업부터 선택한 폴더를 사용합니다. 기존 파일과 실행 기록은 원래 폴더에 남습니다.</p><p id="project-move-error" class="settings-error" role="alert" hidden></p><button class="primary-button" type="submit">이동</button></form>';
  document.body.append(move);let moving=null;
  const importDialog=document.createElement('dialog');importDialog.id='project-import-dialog';importDialog.className='project-settings';
  importDialog.innerHTML='<div class="dialog-heading"><h2>기존 채팅 가져오기</h2><button id="project-import-close" class="icon-button" aria-label="채팅 가져오기 닫기">×</button></div><div id="project-import-list"></div><p id="project-import-error" class="settings-error" role="alert" hidden></p>';
  document.body.append(importDialog);
  function el(tag,text,cls){const e=document.createElement(tag);if(text!==undefined)e.textContent=text;if(cls)e.className=cls;return e;}
  function persist(){try{localStorage.setItem('gpt-local.project-view.v1',JSON.stringify(selected));}catch{}}
  function project(id){return projects.find(p=>p.id===id);}
  function listed(){return projects.filter(p=>p.listed||Object.values(assignments).filter(id=>id===p.id).length>1);}
  function visibleId(chat){const id=assignments[chat]||pending.get(chat);return listed().some(p=>p.id===id)?id:null;}
  function signal(){window.dispatchEvent(new CustomEvent('gpt-projects-changed'));}
  function ingest(data){
    const next=JSON.stringify({projects:data.projects,assignments:data.assignments});
    if(next===signature)return;
    signature=next;projects=data.projects;assignments=data.assignments||{};
    for(const [chat,id] of pending)if(assignments[chat]===id)pending.delete(chat);
    if(selected&&!project(selected)){selected=null;persist();}
    render();signal();
  }
  async function refresh(){
    if(loading)return loading;
    const revision=assignmentRevision;
    loading=a.api('/api/projects').then(data=>{if(revision===assignmentRevision)ingest(data);}).finally(()=>{loading=null;});
    return loading;
  }
  function choose(id){
    selected=id;persist();navSignature='';render();
    window.dispatchEvent(new CustomEvent('gpt-project-navigate'));
    w.setViewProject?.(id);
  }
  function render(){
    const stamp=JSON.stringify([selected,listed().map(p=>[p.id,p.name,chats.filter(c=>(assignments[c.id]||pending.get(c.id))===p.id).length,busy.size?chats.filter(c=>(assignments[c.id]||pending.get(c.id))===p.id&&busy.has(c.id)).length:0])]);
    if(stamp!==navSignature){
      navSignature=stamp;$('project-list').replaceChildren();
      for(const p of listed()){
        const members=chats.filter(c=>(assignments[c.id]||pending.get(c.id))===p.id),working=members.filter(c=>busy.has(c.id)).length;
        const row=el('button',undefined,'project-nav-row'+(selected===p.id?' active':''));
        row.dataset.projectId=p.id;row.title=p.root;row.append(el('span',p.name),el('small',working?working+' 작업 중':String(members.length)));
        row.onclick=()=>choose(p.id);$('project-list').append(row);
      }
      $('project-all').classList.toggle('active',!selected);
    }
    const p=project(selected),show=!activeId&&!!p;
    home.hidden=!show;$('welcome').hidden=!!activeId||show;
    if(show){
      $('starter-actions').hidden=true;$('project-home-title').textContent=p.name;$('project-home-description').textContent=p.description;
      $('project-home-root').textContent=w.shortPath(p);$('project-home-root').title=p.root;$('project-home-chats').replaceChildren();
      for(const chat of chats.filter(c=>(assignments[c.id]||pending.get(c.id))===p.id)){
        const row=el('button',undefined,'project-home-chat');row.dataset.chatId=chat.id;row.append(el('strong',chat.title),el('small',busy.has(chat.id)?'작업 중':new Date(chat.updated_at).toLocaleDateString('ko-KR')));
        row.onclick=()=>window.dispatchEvent(new CustomEvent('gpt-open-source',{detail:{chat_id:chat.id}}));$('project-home-chats').append(row);
      }
      if(!$('project-home-chats').children.length)$('project-home-chats').append(el('p','이 프로젝트에서 첫 채팅을 시작하세요.','field-hint'));
    }
    const actual=project(activeId?(assignments[activeId]||pending.get(activeId)):selected);
    const active=chats.find(chat=>chat.id===activeId);
    const isShared=actual&&listed().some(p=>p.id===actual.id);
    const label=isShared?actual.name:active?w.automaticLabel:actual?.name||"";
    pill.hidden=!label;
    pill.textContent=label;
    pill.title=busy.has(activeId)?"작업이 끝나면 프로젝트를 변경할 수 있습니다.":actual?.root||label;
    pill.setAttribute("aria-label",active?"대화의 프로젝트 변경 · "+label:label);
    pill.disabled=!!active&&busy.has(activeId);
    pill.onclick=()=>active?moveChat(active):choose(actual.id);
    $('project-create').disabled=false;
  }
  async function assign(chatId,target,expected=assignments[chatId]??null){
    let data;
    try{data=await a.api('/api/projects/assign',{chat_id:chatId,project_id:target,expected_project_id:expected});}
    catch(error){await refresh();if(!w.panel.hidden)await w.refresh();throw error;}
    const previous=loading;
    assignmentRevision++;
    pending.delete(chatId);
    const updated=projects.some(project=>project.id===data.project.id)
      ? projects.map(project=>project.id===data.project.id?data.project:project) : [...projects,data.project];
    ingest({projects:updated,assignments:{...assignments,[chatId]:data.project.id}});
    if(previous)await previous.catch(()=>{});
    await refresh().catch(error=>w.notice(error.message));
    return data.project;
  }
  function folderFields(){
    const existing=$('project-folder-method').value==='existing';
    $('project-folder-choice').hidden=!!editing;
    $('project-root-row').hidden=!editing&&!existing;
    $('project-root').required=!editing&&existing;
  }
  $('project-folder-method').onchange=folderFields;
  function openSettings(p=null){
    editing=p;$('project-form-title').textContent=p?'프로젝트 설정':'프로젝트 만들기';
    $('project-name').value=p?.name||'';$('project-description').value=p?.description||'';$('project-root').value=p?.root||'';$('project-root').readOnly=!!p;
    $('project-folder-method').value=p?'existing':'new';folderFields();
    $('project-instructions').value=p?.instructions||'';$('project-settings-note').textContent=p?'공통 지침 변경은 다음 작업부터 적용됩니다.':'이 폴더의 파일을 프로젝트의 모든 채팅이 함께 사용합니다.';
    $('project-settings-error').hidden=true;$('project-submit').textContent=p?'저장':'만들기';modal.showModal();$('project-name').focus();
  }
  $('project-form').onsubmit=async e=>{
    e.preventDefault();$('project-settings-error').hidden=true;$('project-submit').disabled=true;
    try{
      const root=$('project-folder-method').value==='existing'?$('project-root').value.trim():null;
      if(!editing&&root==='')throw Error('기존 폴더의 절대 경로를 입력하세요.');
      const body={name:$('project-name').value,description:$('project-description').value,instructions:$('project-instructions').value};
      const result=await a.api(editing?'/api/projects/update':'/api/projects',editing?{...body,project_id:editing.id,expected_version:editing.details_version}:{...body,root});
      modal.close();await refresh();if(!editing)choose(result.project.id);
    }catch(error){$('project-settings-error').textContent=error.message;$('project-settings-error').hidden=false;}
    finally{$('project-submit').disabled=false;}
  };
  function moveChat(chat){
    moving=chat;$('project-move-title').textContent=chat.title;$('project-move-error').hidden=true;
    $('project-move-target').replaceChildren(new Option(w.automaticLabel,''),...listed().map(p=>new Option(p.name,p.id)));
    $('project-move-target').value=visibleId(chat.id)||'';move.showModal();
  }
  $('project-move-form').onsubmit=async e=>{
    e.preventDefault();
    const submit=e.currentTarget.querySelector('[type=submit]');
    submit.disabled=true;
    try{await assign(moving.id,$('project-move-target').value||null);move.close();}
    catch(error){$('project-move-error').textContent=error.message;$('project-move-error').hidden=false;}
    finally{submit.disabled=false;}
  };
  function importChats(){
    $('project-import-list').replaceChildren();$('project-import-error').hidden=true;
    for(const chat of chats.filter(c=>(assignments[c.id]||pending.get(c.id))!==selected)){
      const row=el('button',chat.title,'project-import-chat');row.disabled=busy.has(chat.id);row.title=row.disabled?'작업 완료 후 이동 가능':'';
      row.onclick=async()=>{try{await assign(chat.id,selected);row.remove();}catch(error){$('project-import-error').textContent=error.message;$('project-import-error').hidden=false;}};$('project-import-list').append(row);
    }
    if(!$('project-import-list').children.length)$('project-import-list').append(el('p','가져올 채팅이 없습니다.','field-hint'));
    importDialog.showModal();
  }
  $('project-create').onclick=()=>openSettings();$('project-edit').onclick=()=>openSettings(project(selected));$('project-form-close').onclick=()=>modal.close();
  $('project-move-close').onclick=()=>move.close();$('project-import-close').onclick=()=>importDialog.close();
  $('project-all').onclick=()=>choose(null);$('project-new-chat').onclick=()=>window.dispatchEvent(new CustomEvent('gpt-project-new-chat'));
  $('project-files').onclick=()=>{w.setViewProject?.(selected);w.open(true);w.selectTab('files');};
  $('project-add-chats').onclick=importChats;
  const controller=window.GPTProjects={
    get selectedProject(){return selected;},get ready(){return ready;},get listedProjects(){return listed();},get:project,refresh,assign,openSettings,moveChat,choose,
    projectForChat(id){return id?(pending.get(id)||assignments[id]||null):selected;},
    adoptChat(id, preferred = null){
      const target = (preferred && listed().some(p => p.id === preferred)) ? preferred : selected;
      if(target)pending.set(id,target);
    },
    async ensureMembership(id){if(pending.has(id)){try{await assign(id,pending.get(id));}catch(error){pending.delete(id);throw error;}}},
    visibleChats(rows){return selected?rows.filter(c=>(pending.get(c.id)||assignments[c.id])===selected):rows;},
    selectForChat(id){if(selected&&id&&(pending.get(id)||assignments[id])!==selected){selected=visibleId(id);persist();navSignature='';}},
    update(rows,current,busyIds){chats=rows;activeId=current;busy=new Set(busyIds);render();},
    chatTitle(id){return chats.find(c=>c.id===id)?.title||'';}
  };
  const ready=a.ready.then(enabled=>enabled?refresh():false).catch(error=>{w.notice(error.message);return false;});
  window.addEventListener('gpt-agent-run-started',()=>refresh().catch(()=>{}));
  window.addEventListener('gpt-agent-event',event=>{if(event.detail.event.type==='settled')refresh().catch(()=>{});});
  window.addEventListener('focus',()=>refresh().catch(()=>{}));
  setInterval(()=>{if(!document.hidden)refresh().catch(()=>{});},12000);
})();
