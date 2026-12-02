"use strict";
(() => {
  const w=window.GPTWorkspace,a=window.GPTAgent,$=id=>document.getElementById(id);
  const tab=document.createElement('button');tab.dataset.tab='memory';tab.textContent='메모리';$('agent-tabs').append(tab);
  const section=document.createElement('section');section.id='agent-memory';section.className='agent-section';section.hidden=true;
  section.innerHTML=`<div class="agent-actions"><input id="memory-query" aria-label="메모리 검색" placeholder="메모리 검색"><button id="memory-new">추가</button></div><div id="memory-list"></div><details><summary>요청별 사용량</summary><div id="agent-usage-summary"></div><div id="agent-usage-list"></div></details>`;w.panel.append(section);
  const dialog=document.createElement('dialog');dialog.className='agent-project-dialog';dialog.innerHTML=`<form id="memory-form"><div class="dialog-heading"><h2>메모리</h2><button type="button" id="memory-close">×</button></div><label>범위<select id="memory-scope"><option value="project">프로젝트</option><option value="global">모든 프로젝트</option></select></label><label>키<input id="memory-key" required maxlength="160"></label><label>내용<textarea id="memory-content" required maxlength="4000" rows="6"></textarea></label><button type="submit">저장</button></form>`;document.body.append(dialog);let editing=null,rows=[];
  let editingProject=null;
  function edit(row=null){editing=row;editingProject=row?.project_id||w.projectId;$('memory-scope').value=row?.scope||'project';$('memory-key').value=row?.key||'';$('memory-content').value=row?.content||'';$('memory-scope').disabled=!!row;$('memory-key').readOnly=!!row;dialog.showModal();}
  $('memory-new').onclick=()=>edit();$('memory-close').onclick=()=>dialog.close();
  const organized=document.createElement('button');organized.textContent='분류 보기';organized.onclick=()=>window.dispatchEvent(new CustomEvent('gpt-open-personal-memory'));section.querySelector('.agent-actions').append(organized);
  $('memory-form').onsubmit=event=>{event.preventDefault();w.action(async()=>{await a.api('/api/memories',{scope:$('memory-scope').value,project_id:editingProject,key:$('memory-key').value,content:$('memory-content').value,expected_version:editing?.version??null});dialog.close();await refresh();});};
  function render(){const query=$('memory-query').value.toLocaleLowerCase();$('memory-list').replaceChildren();for(const row of rows){if(!(row.key+' '+row.content).toLocaleLowerCase().includes(query))continue;
    const card=document.createElement('article');card.className='agent-memory-card';const heading=document.createElement('strong');heading.textContent=row.key;
    const meta=document.createElement('small');meta.textContent=`${row.scope==='global'?'전체':'프로젝트'} · v${row.version} · ${row.status==='active'?'저장됨':row.status==='candidate'?'후보':'출처 재검토'}`;
    const content=document.createElement('p');content.textContent=row.content;card.append(heading,meta,content);
    const controls=document.createElement('div');const update=document.createElement('button');update.textContent='수정';update.onclick=()=>edit(row);controls.append(update);
    const forget=document.createElement('button');forget.textContent='잊기';forget.onclick=()=>w.action(async()=>{await a.api('/api/memories/forget',{memory_id:row.id,expected_version:row.version});await refresh();});controls.append(forget);
    if(row.source_chat_id){const source=document.createElement('button');source.textContent='출처';source.onclick=()=>window.dispatchEvent(new CustomEvent('gpt-open-source',{detail:{chat_id:row.source_chat_id}}));controls.append(source);const quote=document.createElement('blockquote');quote.textContent=row.evidence;card.append(quote);}
    card.append(controls);$('memory-list').append(card);
  }}
  $('memory-query').oninput=render;
  async function refresh(){const project=w.projectId;const result=await a.api('/api/memories'+(project?'?project_id='+project:''));if(project!==w.projectId)return;rows=result.memories;render();
    const usage=await a.api('/api/agent/usage');$('agent-usage-summary').textContent=`기록 ${usage.receipts.length}건 · 사용량 미확인 ${usage.unknown_requests}건`;$('agent-usage-list').replaceChildren();
    for(const row of usage.receipts.slice(0,60)){const line=document.createElement('div');line.textContent=`${row.purpose} · ${row.model} · ${row.usage.total_tokens??'미확인'} tokens`;$('agent-usage-list').append(line);}
  }
  window.addEventListener('gpt-agent-panel-refresh',event=>{if(event.detail.tab==='memory')w.action(refresh);});
  window.addEventListener('gpt-agent-event',event=>{if(event.detail.run.chat_id===w.chatId&&event.detail.event.type==='settled'&&!section.hidden)w.action(refresh);});
})();
