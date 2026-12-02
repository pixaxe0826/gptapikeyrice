"use strict";
(() => {
  const w=window.GPTWorkspace,a=window.GPTAgent;
  const tab=document.createElement('button');tab.dataset.tab='preview';tab.textContent='미리보기';document.getElementById('agent-tabs').append(tab);
  const section=document.createElement('section');section.id='agent-preview';section.className='agent-section';section.hidden=true;
  section.innerHTML=`<div class="agent-actions"><input id="preview-path" aria-label="미리보기 파일" value="index.html"><button id="preview-start">열기</button><button id="preview-check">검사</button><a id="preview-external" target="_blank" rel="noopener">새 창</a></div><iframe id="preview-frame" title="프로젝트 미리보기" sandbox="allow-scripts allow-forms allow-same-origin allow-modals allow-downloads" referrerpolicy="no-referrer"></iframe><div id="preview-status" role="status"></div><details><summary>DOM·콘솔 기록</summary><pre id="preview-result"></pre></details><img id="preview-shot" alt="브라우저 검사 화면" hidden>`;
  w.panel.append(section);let current=null;
  const $=id=>document.getElementById(id);
  function show(preview){current=preview;if(!preview){$('preview-frame').removeAttribute('src');return;}$('preview-frame').src=preview.public_url||preview.url;$('preview-external').href=preview.public_url||preview.url;}
  $('preview-start').onclick=()=>w.action(async()=>{const project=w.projectId;const result=await a.api('/api/preview',{project_id:project,path:$('preview-path').value});if(project===w.projectId)show(result);});
  $('preview-check').onclick=()=>w.action(async()=>{
    if(!current)throw Error('미리보기를 먼저 여세요.');
    const project=w.projectId,chat=w.chatId,preview=current;
    const call=(tool,args={})=>a.api('/api/browser',{project_id:project,chat_id:chat,tool,arguments:args});
    const result=await call('browser_open',{url:preview.url});if(project!==w.projectId||chat!==w.chatId)return;$('preview-result').textContent=JSON.stringify(result,null,2);$('preview-status').textContent=`${result.title} · JS 오류 ${result.page_errors.length} · 요소 ${result.elements.length}`;
    const shot=await call('browser_screenshot');if(project!==w.projectId||chat!==w.chatId)return;$('preview-shot').src=shot.url;$('preview-shot').hidden=false;
  });
  window.addEventListener('gpt-agent-panel-refresh',event=>{if(event.detail.tab==='preview'&&w.projectId)w.action(async()=>{const project=w.projectId;const {preview}=await a.api('/api/preview?project_id='+project);if(project===w.projectId)show(preview);});});
  window.addEventListener('gpt-agent-chat',()=>{show(null);$('preview-result').textContent='';$('preview-status').textContent='';$('preview-shot').hidden=true;});
  window.addEventListener('gpt-agent-event',event=>{const {run,event:item}=event.detail;if(run.chat_id!==w.chatId||item.type!=='tool.result')return;
    if(item.data.name==='preview_open'&&item.data.result?.url)show(item.data.result);
    if(item.data.name==='browser_screenshot'&&item.data.result?.url){$('preview-shot').src=item.data.result.url;$('preview-shot').hidden=false;}
  });
})();
