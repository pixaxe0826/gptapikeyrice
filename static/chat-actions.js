"use strict";
(() => {
  const a=window.GPTAgent,$=id=>document.getElementById(id);
  let chats=[],busy=new Set(),activeId=null,target=null,trigger=null,archived=[];
  const menu=document.createElement('div');menu.id='chat-context-menu';menu.className='chat-context-menu';menu.hidden=true;menu.setAttribute('role','menu');menu.setAttribute('aria-label','채팅 관리');
  menu.innerHTML='<div id="chat-menu-title"></div><button data-action="rename" role="menuitem">이름 변경</button><button data-action="pin" role="menuitem">상단 고정</button><button data-action="archive" role="menuitem">보관</button><button data-action="move" role="menuitem">프로젝트로 옮기기</button><button data-action="delete" role="menuitem" class="danger">삭제</button>';document.body.append(menu);
  menu.setAttribute('popover','manual');
  const rename=document.createElement('dialog');rename.id='chat-rename-dialog';rename.className='chat-management-dialog';
  rename.innerHTML='<form id="chat-rename-form"><div class="dialog-heading"><h2>이름 변경</h2><button type="button" id="chat-rename-close" class="icon-button" aria-label="이름 변경 닫기">×</button></div><label for="chat-rename-title">채팅 제목</label><input id="chat-rename-title" maxlength="200" required autocomplete="off"><p id="chat-rename-error" class="settings-error" hidden role="alert"></p><button id="chat-rename-save" type="submit" class="primary-button">저장</button></form>';document.body.append(rename);let renaming=null;
  const archive=document.createElement('dialog');archive.id='chat-archive-dialog';archive.className='chat-management-dialog chat-archive-dialog';
  archive.innerHTML='<div class="dialog-heading"><h2>보관함</h2><button id="chat-archive-close" class="icon-button" aria-label="보관함 닫기">×</button></div><input id="chat-archive-query" type="search" placeholder="보관한 대화 검색" aria-label="보관한 대화 검색"><div id="chat-archive-list"></div><p id="chat-archive-error" class="settings-error" hidden role="alert"></p>';document.body.append(archive);
  const archiveButton=document.createElement('button');archiveButton.id='chat-archives';archiveButton.className='sidebar-action';archiveButton.innerHTML='<span aria-hidden="true">▱</span> 보관함';$('knowledge').before(archiveButton);
  const restore=document.createElement('button');restore.id='chat-restore';restore.hidden=true;restore.textContent='보관 해제';restore.className='chat-restore';document.querySelector('.topbar-right').prepend(restore);
  function signal(name,detail){window.dispatchEvent(new CustomEvent(name,{detail}));}
  function row(id){return chats.find(c=>c.id===id)||archived.find(c=>c.id===id);}
  function close(focus=false){if(menu.matches(':popover-open'))menu.hidePopover();menu.hidden=true;if(focus)trigger?.focus();target=null;}
  function configure(chat){
    $('chat-menu-title').textContent=chat.title;menu.querySelector('[data-action=pin]').textContent=chat.pinned?'상단 고정 해제':'상단 고정';
    menu.querySelector('[data-action=archive]').textContent=chat.archived?'보관 해제':'보관';
    for(const key of ['archive','move','delete'])menu.querySelector('[data-action='+key+']').disabled=busy.has(chat.id)||(key==='move'&&chat.archived);
  }
  function open(id,x,y,source){
    const chat=row(id);if(!chat)return;
    close();target=id;trigger=source;(archive.open?archive:document.body).append(menu);configure(chat);menu.hidden=false;if(menu.showPopover)menu.showPopover();
    menu.style.left=Math.max(8,Math.min(x,innerWidth-menu.offsetWidth-8))+'px';
    menu.style.top=Math.max(8,Math.min(y,innerHeight-menu.offsetHeight-8))+'px';
    menu.querySelector('button:not(:disabled)')?.focus();
  }
  async function update(chat,changes){
    const result=await a.api('/api/chats/preferences',{chat_id:chat.id,expected_version:chat.preference_version||0,changes});
    Object.assign(chat,result.preferences);signal('gpt-chat-preferences',{preferences:result.preferences,changes});
    if(archive.open)await refreshArchives();return result.preferences;
  }
  async function action(work){try{await work();}catch(error){signal('gpt-chat-action-error',error.message);}}
  menu.onclick=event=>{
    const key=event.target.closest('[data-action]')?.dataset.action,chat=row(target);if(!key||!chat)return;close();
    if(key==='rename'){renaming=chat;$('chat-rename-title').value=chat.title;$('chat-rename-error').hidden=true;rename.showModal();$('chat-rename-title').select();}
    if(key==='pin')action(()=>update(chat,{pinned:!chat.pinned}));
    if(key==='archive')action(()=>update(chat,{archived:!chat.archived}));
    if(key==='move')window.GPTProjects.moveChat(chat);
    if(key==='delete')signal('gpt-chat-delete-request',{chat_id:chat.id});
  };
  $('chat-rename-form').onsubmit=async event=>{
    event.preventDefault();$('chat-rename-error').hidden=true;$('chat-rename-save').disabled=true;
    try{await update(renaming,{title:$('chat-rename-title').value});rename.close();}
    catch(error){$('chat-rename-error').textContent=error.message;$('chat-rename-error').hidden=false;}
    finally{$('chat-rename-save').disabled=false;}
  };
  $('chat-rename-close').onclick=()=>rename.close();
  function renderArchives(){
    const list=$('chat-archive-list');list.replaceChildren();const query=$('chat-archive-query').value.toLocaleLowerCase();
    for(const chat of archived.filter(c=>c.title.toLocaleLowerCase().includes(query))){
      const article=document.createElement('article');article.className='archived-chat';article.dataset.chatId=chat.id;
      const name=document.createElement('button');name.className='archived-chat-name';name.textContent=chat.title;name.onclick=()=>{archive.close();signal('gpt-open-source',{chat_id:chat.id});};
      const date=document.createElement('small');date.textContent=new Date(chat.updated_at).toLocaleDateString('ko-KR');
      const bring=document.createElement('button');bring.textContent='복원';bring.onclick=()=>action(()=>update(chat,{archived:false}));
      const more=document.createElement('button');more.textContent='⋯';more.setAttribute('aria-label',chat.title+' 더 보기');more.onclick=()=>{const box=more.getBoundingClientRect();open(chat.id,box.right,box.bottom,more);};
      article.append(name,date,bring,more);list.append(article);
    }
    if(!list.children.length){const empty=document.createElement('p');empty.className='field-hint';empty.textContent=query?'검색 결과가 없습니다.':'보관한 대화가 없습니다.';list.append(empty);}
  }
  async function refreshArchives(){archived=(await a.api('/api/chats/archived')).chats;renderArchives();}
  archiveButton.onclick=()=>{archive.showModal();$('chat-archive-query').value='';$('chat-archive-error').hidden=true;refreshArchives().catch(error=>{$('chat-archive-error').textContent=error.message;$('chat-archive-error').hidden=false;});};
  $('chat-archive-close').onclick=()=>archive.close();$('chat-archive-query').oninput=renderArchives;
  restore.onclick=()=>action(()=>update(row(activeId),{archived:false}));
  document.addEventListener('contextmenu',event=>{
    const chat=event.target.closest('.chat-row[data-chat-id],.project-home-chat[data-chat-id],.archived-chat[data-chat-id]');
    if(!chat)return;event.preventDefault();open(chat.dataset.chatId,event.clientX,event.clientY,chat.querySelector('button')||chat);
  });
  document.addEventListener('pointerdown',event=>{if(!menu.hidden&&!menu.contains(event.target))close();});
  document.addEventListener('keydown',event=>{
    if(menu.hidden){
      if(event.key==='ContextMenu'||event.shiftKey&&event.key==='F10'){const node=document.activeElement?.closest('[data-chat-id]');if(node){event.preventDefault();const box=node.getBoundingClientRect();open(node.dataset.chatId,box.left+30,box.bottom,document.activeElement);}}
      return;
    }
    const buttons=[...menu.querySelectorAll('button:not(:disabled)')],index=buttons.indexOf(document.activeElement);
    if(event.key==='Escape'){event.preventDefault();event.stopPropagation();close(true);}
    if(['ArrowDown','ArrowUp','Home','End'].includes(event.key)){event.preventDefault();buttons[event.key==='Home'?0:event.key==='End'?buttons.length-1:(index+(event.key==='ArrowDown'?1:-1)+buttons.length)%buttons.length]?.focus();}
  },true);
  window.addEventListener('resize',()=>close());
  document.addEventListener('scroll',event=>{if(!menu.contains(event.target))close();},true);
  window.addEventListener('gpt-chat-deleted',()=>{if(archive.open)refreshArchives().catch(()=>{});});
  window.GPTChatActions={
    openFor(id,button){const box=button.getBoundingClientRect();open(id,box.right,box.bottom,button);},
    update(rows,current,busyIds){chats=rows;activeId=current;busy=new Set(busyIds);restore.hidden=!row(current)?.archived;if(target){const chat=row(target);if(chat)configure(chat);else close();}}
  };
  signal('gpt-chat-actions-ready');
})();
