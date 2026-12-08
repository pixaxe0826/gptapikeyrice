"use strict";
(() => {
  const workspace=window.GPTWorkspace, agent=window.GPTAgent;
  const tab=document.createElement("button");tab.dataset.tab="mcp";tab.textContent="MCP";
  document.getElementById("agent-tabs").append(tab);
  const section=document.createElement("section");
  section.id="agent-mcp";section.className="agent-section";section.hidden=true;
  section.innerHTML=`<label>적용 범위 <select id="mcp-scope"><option value="project">현재 프로젝트</option><option value="global">전역</option></select></label>
    <div id="mcp-servers"></div>
    <details><summary>서버 설정</summary><form id="mcp-edit">
      <label>이름 <input id="mcp-name" required autocomplete="off"></label>
      <label>설정 (JSON)<textarea id="mcp-config" rows="6" required spellcheck="false" placeholder='{"command":"python","args":["server.py"],"permission":"ask"}'></textarea></label>
      <label>Bearer 토큰 <input id="mcp-token" type="password" autocomplete="new-password"></label>
      <button type="submit">저장</button>
    </form></details>
    <details><summary>Codex config.toml 가져오기</summary><form id="mcp-import">
      <label>TOML 파일 <input id="mcp-toml" type="file" accept=".toml" required></label>
      <button type="submit">가져오기</button>
    </form></details>`;
  workspace.panel.append(section);
  const $=id=>document.getElementById(id);
  const scope=()=>({scope:$("mcp-scope").value,project_id:workspace.projectId});
  function actionButton(label, callback){
    const node=document.createElement("button");node.type="button";node.textContent=label;
    node.onclick=()=>workspace.action(callback);return node;
  }
  async function mutate(action, args){
    const target=scope();
    await agent.api("/api/mcp",{...target,action,...args});
    if(scope().project_id===target.project_id&&scope().scope===target.scope)await load();
  }
  async function load(){
    const target=scope(), out=$("mcp-servers");
    if(target.scope==="project"&&!target.project_id){out.textContent="프로젝트를 먼저 선택하세요.";return;}
    const params=new URLSearchParams({scope:target.scope,project_id:target.project_id||""});
    const {servers}=await agent.api("/api/mcp?"+params);
    if(scope().project_id!==target.project_id||scope().scope!==target.scope)return;
    out.replaceChildren();
    for(const {name,config,status,note,protocol,tools,logs,inherits} of servers){
      const card=document.createElement("details"), label=document.createElement("summary");
      label.textContent=[name,status,protocol,inherits?"전역":""].filter(Boolean).join(" · ");
      card.append(label);
      const list=document.createElement("ul");
      for(const tool of tools){
        const item=document.createElement("li");item.textContent=tool.name+" · "+tool.description;list.append(item);
      }
      if(tools.length)card.append(list);
      if(note||logs){
        const output=document.createElement("pre");output.className="agent-log";output.textContent=[note,logs].filter(Boolean).join("\n");
        card.append(output);
      }
      const actions=document.createElement("div");actions.className="agent-actions";
      actions.append(actionButton(config.enabled?"비활성화":"활성화",()=>mutate("toggle",{name,enabled:!config.enabled})));
      if(workspace.projectId&&config.enabled)actions.append(actionButton("연결 확인",()=>mutate("refresh",{name})));
      actions.append(actionButton("편집",async()=>{
        $("mcp-name").value=name;
        const {env_names,...editable}=config;
        $("mcp-config").value=JSON.stringify(editable,null,2);
        $("mcp-token").value="";
        $("mcp-edit").closest("details").open=true;
      }));
      if(!inherits)actions.append(actionButton("설정 삭제",async()=>{
        if(confirm(name+" 설정을 삭제할까요?"))await mutate("remove",{name});
      }));
      card.append(actions);out.append(card);
    }
  }
  $("mcp-scope").onchange=()=>workspace.action(load);
  $("mcp-edit").onsubmit=event=>{
    event.preventDefault();
    workspace.action(async()=>{
      const config=JSON.parse($("mcp-config").value);
      const token=$("mcp-token").value;
      if(token)config.bearer_token=token;
      await mutate("save",{name:$("mcp-name").value,config});
      $("mcp-config").value="";$("mcp-token").value="";
      $("mcp-edit").closest("details").open=false;
    });
  };
  $("mcp-import").onsubmit=event=>{
    event.preventDefault();
    workspace.action(async()=>{
      const input=$("mcp-toml");
      if(input.files[0].size>250000)throw new Error("TOML 파일 크기를 확인하세요.");
      await mutate("import",{toml:await input.files[0].text()});
      input.value="";
    });
  };
  window.addEventListener("gpt-agent-panel-refresh",event=>{
    if(event.detail.tab==="mcp")workspace.action(load);
  });
})();
