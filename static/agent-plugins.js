"use strict";
(() => {
  const workspace=window.GPTWorkspace, agent=window.GPTAgent;
  const $=id=>document.getElementById(id);
  const tab=document.createElement("button");tab.dataset.tab="plugins";tab.textContent="플러그인";$("agent-tabs").append(tab);
  const panel=document.createElement("section");panel.id="agent-plugins";panel.className="agent-section";panel.hidden=true;
  panel.innerHTML=`<label>범위 <select id="plugins-scope"><option value="global">전역</option><option value="project">현재 프로젝트</option></select></label>
  <form id="plugins-install"><label>설치 원본 <select id="plugins-source-type"><option value="folder">서버 로컬 폴더</option><option value="git">Git URL</option></select></label>
  <label>위치 <input id="plugins-source" required autocomplete="off"></label><button type="submit">설치</button></form><div id="plugins-list"></div>`;
  workspace.panel.append(panel);
  function pickScope() {
    if (!workspace.projectId) $("plugins-scope").value = "global";
    $("plugins-scope").querySelector('[value="project"]').disabled = !workspace.projectId;
  }
  const current=()=>({scope:$("plugins-scope").value,project_id:workspace.projectId});
  async function refresh(){
    pickScope();
    const selection=current(), list=$("plugins-list");
    const query=new URLSearchParams({...selection,project_id:selection.project_id||""});
    const {plugins}=await agent.api("/api/plugins?"+query);
    if(JSON.stringify(selection)!==JSON.stringify(current()))return;
    list.replaceChildren();
    if (!plugins.length) list.textContent = "설치된 플러그인이 없습니다.";
    for(const plugin of plugins){
      const card=document.createElement("details"), summary=document.createElement("summary");
      summary.textContent=plugin.name+" "+plugin.version+" · "+(plugin.enabled?"활성":"비활성");
      card.append(summary);
      const permissions=document.createElement("p");
      permissions.textContent="권한 · "+plugin.permissions.join(", ");card.append(permissions);
      for(const skill of plugin.skills){
        const item=document.createElement("p");item.textContent=skill.name+" · "+skill.description;card.append(item);
      }
      if(plugin.commands.length){
        const item=document.createElement("p");item.textContent=plugin.commands.map(command=>"/"+command.id).join(", ");card.append(item);
      }
      const buttons=document.createElement("div");buttons.className="agent-actions";
      const toggle=document.createElement("button");toggle.textContent=plugin.enabled?"비활성화":"활성화";
      toggle.onclick=()=>workspace.action(()=>mutate({action:"toggle",name:plugin.name,enabled:!plugin.enabled}));
      const remove=document.createElement("button");remove.textContent="삭제";
      remove.onclick=()=>{if(confirm(plugin.name+" 플러그인을 삭제할까요?"))workspace.action(()=>mutate({action:"remove",name:plugin.name}));};
      buttons.append(toggle,remove);card.append(buttons);list.append(card);
    }
  }
  async function mutate(body){await agent.api("/api/plugins",{...current(),...body});await refresh();}
  $("plugins-install").onsubmit=event=>{
    event.preventDefault();
    workspace.action(async()=>{
      await mutate({action:"install",source:$("plugins-source").value,source_type:$("plugins-source-type").value});
      $("plugins-source").value="";
    });
  };
  $("plugins-scope").onchange=()=>workspace.action(refresh);
  window.addEventListener("gpt-project-selected",pickScope);
  window.addEventListener("gpt-agent-panel-refresh",event=>{if(event.detail.tab==="plugins")workspace.action(refresh);});
})();
