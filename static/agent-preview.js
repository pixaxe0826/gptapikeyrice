"use strict";
(() => {
  const workspace=window.GPTWorkspace, agent=window.GPTAgent, ui=window.GPTSettings;
  const section=document.createElement("section");
  section.id="agent-preview";section.className="agent-section settings-surface";section.hidden=true;
  section.innerHTML=`<div class="setting-card">
    <label class="setting-field">HTML 파일<select id="preview-path"><option value="">파일 선택</option></select></label>
    <div class="setting-actions"><button id="preview-more" hidden>파일 더 보기</button><button type="button" data-variant="primary" id="preview-start" disabled>열기</button>
    <button id="preview-check" disabled>검사</button><button id="preview-external" disabled>새 창</button></div>
    <p id="preview-status" class="setting-status" role="status"></p>
    <iframe id="preview-frame" title="프로젝트 미리보기" sandbox="allow-scripts allow-forms allow-same-origin allow-modals allow-downloads" referrerpolicy="no-referrer" hidden></iframe>
    <pre id="preview-result"></pre><img id="preview-shot" alt="브라우저 검사 화면" hidden>
  </div>`;
  workspace.panel.append(section);
  const $=id=>document.getElementById(id), result=$("preview-result"), frame=$("preview-frame"), picker=$("preview-path"), shot=$("preview-shot");
  const disclosure=ui.disclosure("DOM·콘솔 기록",result);
  shot.before(disclosure);
  disclosure.hidden=true;
  let current=null, cursor=null, projectId=null;
  function show(value) {
    const previous=current?.url;current=value;
    frame.hidden=!value;
    $("preview-check").disabled=!value;$("preview-external").disabled=!value;
    if(!value){frame.removeAttribute("src");return;}
    if(previous!==value.url)frame.src=value.public_url||value.url;
  }
  function buttons() {
    $("preview-start").disabled=!picker.value;
    $("preview-start").title=picker.value?"":"HTML 파일을 선택하세요.";
    $("preview-more").hidden=!cursor;
  }
  function clear() {
    show(null);projectId=null;cursor=null;
    picker.replaceChildren(new Option("파일 선택",""));buttons();
    result.textContent="";$("preview-status").textContent="";shot.hidden=true;disclosure.hidden=true;
  }
  async function list(more=false) {
    const id=workspace.projectId;
    if(id!==projectId){clear();projectId=id;}
    if(!id){workspace.guide("preview",true);return;}
    const params=new URLSearchParams({project_id:id,files:"1"});
    if(more&&cursor)params.set("cursor",cursor);
    const data=await agent.api("/api/preview?"+params);
    if(id!==workspace.projectId)return;
    const selected=picker.value;
    if(!more)picker.replaceChildren(new Option("파일 선택",""));
    for(const path of data.pages)picker.add(new Option(path,path));
    if([...picker.options].some(option=>option.value===selected))picker.value=selected;
    cursor=data.next_cursor;
    buttons();show(data.preview);
    workspace.guide("preview",picker.options.length<=1&&!data.preview);
    $("preview-status").textContent=picker.options.length<=1
      ? cursor?"이 목록에 HTML 파일이 없습니다. 다음 파일을 확인할 수 있습니다.":"프로젝트에 HTML 파일이 없습니다."
      : current?"미리보기를 열었습니다.":"HTML 파일을 선택하세요.";
  }
  picker.onchange=buttons;
  $("preview-more").onclick=()=>workspace.action(()=>list(true));
  $("preview-external").onclick=()=>{if(current)window.open(current.public_url||current.url,"_blank","noopener");};
  $("preview-start").onclick=()=>workspace.action(async()=>{
    const id=workspace.projectId;
    const data=await agent.api("/api/preview",{project_id:id,path:picker.value});
    if(id===workspace.projectId){show(data);$("preview-status").textContent="미리보기를 열었습니다.";workspace.guide("preview",false);}
  });
  $("preview-check").onclick=()=>workspace.action(async()=>{
    if(!current)return;
    const id=workspace.projectId,chat=workspace.chatId,preview=current;
    const call=(tool,args={})=>agent.api("/api/browser",{project_id:id,chat_id:chat,tool,arguments:args});
    const page=await call("browser_open",{url:preview.url});
    if(id!==workspace.projectId||chat!==workspace.chatId)return;
    result.textContent=JSON.stringify(page,null,2);disclosure.hidden=false;
    $("preview-status").textContent=`${page.title} · JS 오류 ${page.page_errors.length} · 요소 ${page.elements.length}`;
    const image=await call("browser_screenshot");
    if(id===workspace.projectId&&chat===workspace.chatId){shot.src=image.url;shot.hidden=false;}
  });
  window.addEventListener("gpt-agent-panel-refresh",({detail})=>{if(detail.tab==="preview")workspace.action(list);});
  window.addEventListener("gpt-agent-chat",clear);
  window.addEventListener("gpt-agent-event",({detail:{run,event}})=>{
    if(run.chat_id!==workspace.chatId||event.type!=="tool.result")return;
    if(event.data.name==="preview_open"&&event.data.result?.url){show(event.data.result);workspace.guide("preview",false);}
    if(event.data.name==="browser_screenshot"&&event.data.result?.url){shot.src=event.data.result.url;shot.hidden=false;}
  });
  clear();
})();
