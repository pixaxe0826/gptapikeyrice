"use strict";
(() => {
  const w=window.GPTWorkspace,a=window.GPTAgent,ui=window.GPTSettings,$=id=>document.getElementById(id);
  const section=document.createElement('section');section.id='agent-memory';section.className='agent-section settings-surface';section.hidden=true;
  section.innerHTML=`<div class="setting-card"><h4>프로젝트 기억</h4>
    <p class="setting-help">저장한 결정과 선호를 다음 작업에 참고합니다. 저장된 내용을 찾거나 수정할 수 있습니다.</p>
    <label class="setting-switch-row">이전 대화와 프로젝트 기억 사용<input id="memory-recall" type="checkbox" role="switch"></label>
    <p id="memory-recall-status" class="setting-status" role="status"></p>
    <label class="setting-field">메모리 검색<input id="memory-query" placeholder="저장한 내용 찾기"></label>
    <div class="setting-actions"><button id="memory-new" data-variant="primary">추가</button></div>
    </div><div id="memory-list"></div>`;w.panel.append(section);
  const dialog=document.createElement('dialog');dialog.className='agent-project-dialog settings-surface';dialog.innerHTML=`<form id="memory-form"><div class="dialog-heading"><h2>메모리</h2><button type="button" id="memory-close">×</button></div><label class="setting-field">범위<select id="memory-scope"><option value="project">프로젝트</option><option value="global">모든 프로젝트</option></select></label><label class="setting-field">키<input id="memory-key" required maxlength="160"></label><label class="setting-field">내용<textarea id="memory-content" required maxlength="4000" rows="6"></textarea></label><button data-variant="primary" type="submit">저장</button></form>`;document.body.append(dialog);let editing=null,rows=[];
  let editingProject=null;
  function edit(row=null){editing=row;editingProject=row?.project_id||w.projectId;$('memory-scope').value=row?.scope||'project';$('memory-key').value=row?.key||'';$('memory-content').value=row?.content||'';$('memory-scope').disabled=!!row;$('memory-key').readOnly=!!row;dialog.showModal();}
  $('memory-new').onclick=()=>edit();$('memory-close').onclick=()=>dialog.close();
  const organized=ui.button('분류 보기',()=>window.dispatchEvent(new CustomEvent('gpt-open-personal-memory')));section.querySelector('.setting-actions').append(organized);
  const recall=$('memory-recall'), status=$('memory-recall-status');
  window.addEventListener('gpt-project-selected',({detail:{project}})=>{
    recall.checked=!!project?.config.memory;recall.disabled=!project;
    if(!project)status.textContent='프로젝트를 선택하면 설정할 수 있습니다.';
  });
  recall.onchange=async()=>{
    const id=w.projectId, value=recall.checked;recall.disabled=true;
    try{await a.api('/api/projects/config',{project_id:id,memory:value});await window.GPTProjects.refresh();if(id===w.projectId)status.textContent='저장됨';}
    catch(error){if(id===w.projectId){recall.checked=!value;status.textContent=error.message;}}
    finally{if(id===w.projectId)recall.disabled=false;}
  };
  $('memory-form').onsubmit=event=>{event.preventDefault();w.action(async()=>{await a.api('/api/memories',{scope:$('memory-scope').value,project_id:editingProject,key:$('memory-key').value,content:$('memory-content').value,expected_version:editing?.version??null});dialog.close();await refresh();});};
  function render(){const query=$('memory-query').value.toLocaleLowerCase();$('memory-list').replaceChildren();for(const row of rows){if(!(row.key+' '+row.content).toLocaleLowerCase().includes(query))continue;
    const card=document.createElement('article');card.className='agent-memory-card setting-card';const heading=document.createElement('strong');heading.textContent=row.key;
    const meta=document.createElement('small');meta.textContent=`${row.scope==='global'?'전체':'프로젝트'} · v${row.version} · ${row.status==='active'?'저장됨':row.status==='candidate'?'후보':'출처 재검토'}`;
    const content=document.createElement('p');content.textContent=row.content;card.append(heading,meta,content);
    const controls=document.createElement('div');controls.className='setting-actions';const update=document.createElement('button');update.textContent='수정';update.onclick=()=>edit(row);controls.append(update);
    const forget=document.createElement('button');forget.dataset.variant='danger';forget.textContent='잊기';forget.onclick=()=>w.action(async()=>{if(!await ui.confirm('메모리 삭제','선택한 메모리를 삭제할까요?','삭제'))return;await a.api('/api/memories/forget',{memory_id:row.id,expected_version:row.version});await refresh();});controls.append(forget);
    if(row.source_chat_id){const source=document.createElement('button');source.textContent='출처';source.onclick=()=>window.dispatchEvent(new CustomEvent('gpt-open-source',{detail:{chat_id:row.source_chat_id}}));controls.append(source);const quote=document.createElement('blockquote');quote.textContent=row.evidence;card.append(quote);}
    card.append(controls);$('memory-list').append(card);
  }}
  $('memory-query').oninput=render;
  async function refresh(){const project=w.projectId;const result=await a.api('/api/memories'+(project?'?project_id='+project:''));if(project!==w.projectId)return;rows=result.memories;render();w.guide('memory',!rows.length);
  }
  window.addEventListener('gpt-agent-panel-refresh',event=>{if(event.detail.tab==='memory')w.action(refresh);});
  window.addEventListener('gpt-agent-event',event=>{if(event.detail.run.chat_id===w.chatId&&event.detail.event.type==='settled'&&!section.hidden)w.action(refresh);});
})();
