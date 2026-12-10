"use strict";
(() => {
  const workspace=window.GPTWorkspace, agent=window.GPTAgent;
  const tab=document.createElement("button");tab.dataset.tab="mcp";tab.textContent="MCP";
  document.getElementById("agent-tabs").append(tab);
  const section=document.createElement("section");
  section.id="agent-mcp";section.className="agent-section";section.hidden=true;
  section.innerHTML=`<label>적용 범위 <select id="mcp-scope"><option value="global">전역</option><option value="project">현재 프로젝트</option></select></label>
    <div id="mcp-servers"></div>
    <details><summary>서버 설정</summary><form id="mcp-edit">
      <label>이름 <input id="mcp-name" required autocomplete="off"></label>
      <div id="mcp-fields">
        <label>연결 방식 <select id="mcp-transport"><option value="stdio">stdio</option><option value="http">HTTP</option></select></label>
        <div id="mcp-stdio">
          <label>명령 <input id="mcp-command" autocomplete="off"></label>
          <label>인자 · 한 줄에 하나<textarea id="mcp-args" rows="3" spellcheck="false"></textarea></label>
          <label>작업 폴더 <input id="mcp-cwd" placeholder="." autocomplete="off"></label>
        </div>
        <div id="mcp-http" hidden>
          <label>서버 URL <input id="mcp-url" type="url" placeholder="https://…" autocomplete="off"></label>
          <label>Bearer 토큰 <input id="mcp-token" type="password" autocomplete="new-password"></label>
          <label><input id="mcp-clear-token" type="checkbox">저장된 Bearer 토큰 삭제</label>
        </div>
        <div id="mcp-env-fields">
          <p class="field-hint" id="mcp-saved-env"></p>
          <div id="mcp-env"></div>
          <button id="mcp-add-env" type="button">환경 변수 추가</button>
          <label><input id="mcp-clear-env" type="checkbox">저장된 환경 변수 삭제</label>
          <p class="field-hint">새 환경 변수를 입력하면 이 서버의 기존 환경 변수를 교체합니다.</p>
        </div>
        <label>도구 권한 <select id="mcp-permission"><option value="ask">승인 요청</option><option value="auto">허용</option><option value="deny">거절</option></select></label>
        <label><input id="mcp-enabled" type="checkbox" checked>서버 활성화</label>
        <label><input id="mcp-trusted" type="checkbox" aria-describedby="mcp-trust-help">신뢰한 서버</label>
        <p class="field-hint" id="mcp-trust-help">계획 모드에서는 신뢰한 서버가 읽기 전용으로 표시한 도구만 사용할 수 있습니다.</p>
      </div>
      <label><input id="mcp-json" type="checkbox">JSON 편집</label>
      <textarea id="mcp-config" aria-label="MCP 설정 JSON" rows="6" spellcheck="false" hidden></textarea>
      <button type="submit">저장</button>
    </form></details>
    <details><summary>Codex config.toml 가져오기</summary><form id="mcp-import">
      <label>TOML 파일 <input id="mcp-toml" type="file" accept=".toml" required></label>
      <button type="submit">가져오기</button>
    </form></details>`;
  workspace.panel.append(section);
  const $=id=>document.getElementById(id);
  const scope=()=>({scope:$("mcp-scope").value,project_id:workspace.projectId});
  let advanced = {};
  function pickScope() {
    if (!workspace.projectId) $("mcp-scope").value = "global";
    $("mcp-scope").querySelector('[value="project"]').disabled = !workspace.projectId;
  }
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
    pickScope();
    const target=scope(), out=$("mcp-servers");
    const params=new URLSearchParams({scope:target.scope,project_id:target.project_id||""});
    const {servers}=await agent.api("/api/mcp?"+params);
    if(scope().project_id!==target.project_id||scope().scope!==target.scope)return;
    out.replaceChildren();
    if (!servers.length) out.textContent = "등록된 MCP 서버가 없습니다.";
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
      if(config.enabled)actions.append(actionButton("연결 시험",async()=>{
        await mutate("refresh",{name});
        [...out.querySelectorAll("details")].find(item=>item.dataset.server===name)?.setAttribute("open","");
      }));
      card.dataset.server=name;
      actions.append(actionButton("편집",async()=>{
        $("mcp-name").value=name;
        fill(config);
        $("mcp-edit").closest("details").open=true;
      }));
      if(!inherits)actions.append(actionButton("설정 삭제",async()=>{
        if(confirm(name+" 설정을 삭제할까요?"))await mutate("remove",{name});
      }));
      card.append(actions);out.append(card);
    }
  }
  function transportChanged() {
    const http = $("mcp-transport").value === "http";
    $("mcp-http").hidden = http === false;
    $("mcp-stdio").hidden = http;
    $("mcp-env-fields").hidden = http;
  }
  function addEnv(name = "", value = "") {
    const row = document.createElement("div");
    row.className = "settings-fields";
    const key = document.createElement("input"), secret = document.createElement("input");
    key.setAttribute("aria-label", "환경 변수 이름");
    key.placeholder = "변수 이름"; key.value = name;
    secret.setAttribute("aria-label", "환경 변수 비밀값");
    secret.type = "password"; secret.autocomplete = "new-password"; secret.value = value;
    row.append(key, secret, actionButton("제거", () => row.remove()));
    $("mcp-env").append(row);
  }
  function fill(config = {}) {
    const {command, args, cwd, url, permission, enabled, trusted, env_names, env, bearer_token, ...rest} = config;
    advanced = rest;
    $("mcp-transport").value = url ? "http" : "stdio";
    $("mcp-command").value = command || "";
    $("mcp-args").value = (args || []).join("\n");
    $("mcp-cwd").value = cwd || "";
    $("mcp-url").value = url || "";
    $("mcp-token").value = bearer_token || "";
    $("mcp-permission").value = permission || "ask";
    $("mcp-enabled").checked = enabled !== false;
    $("mcp-trusted").checked = trusted === true;
    $("mcp-clear-env").checked = false; $("mcp-clear-token").checked = false;
    $("mcp-env").replaceChildren();
    for (const [name, value] of Object.entries(env || {})) addEnv(name, value);
    $("mcp-saved-env").textContent = env_names?.length ? "저장된 변수 · " + env_names.join(", ") : "";
    $("mcp-json").checked = false;
    $("mcp-config").hidden = true; $("mcp-fields").hidden = false;
    transportChanged();
  }
  function formConfig() {
    const config = {...advanced, enabled:$("mcp-enabled").checked, trusted:$("mcp-trusted").checked, permission:$("mcp-permission").value};
    if ($("mcp-transport").value === "http") {
      config.url = $("mcp-url").value.trim();
      if ($("mcp-token").value || $("mcp-clear-token").checked) config.bearer_token = $("mcp-token").value;
    } else {
      config.command = $("mcp-command").value.trim();
      config.args = $("mcp-args").value ? $("mcp-args").value.split("\n") : [];
      if ($("mcp-cwd").value) config.cwd = $("mcp-cwd").value;
      const env = Object.create(null);
      for (const row of $("mcp-env").children) {
        const [key, secret] = row.querySelectorAll("input");
        if (key.value.trim()) env[key.value.trim()] = secret.value;
      }
      if (Object.keys(env).length || $("mcp-clear-env").checked) config.env = env;
    }
    return config;
  }
  $("mcp-transport").onchange = transportChanged;
  $("mcp-add-env").onclick = () => addEnv();
  $("mcp-json").onchange = () => workspace.action(async()=>{
    if ($("mcp-json").checked) {
      $("mcp-config").value = JSON.stringify(formConfig(),null,2);
      $("mcp-config").hidden = false; $("mcp-fields").hidden = true;
    } else {
      try { fill(JSON.parse($("mcp-config").value)); }
      catch (error) { $("mcp-json").checked = true; throw error; }
    }
  });
  $("mcp-scope").onchange=()=>workspace.action(load);
  $("mcp-edit").onsubmit=event=>{
    event.preventDefault();
    workspace.action(async()=>{
      const config=$("mcp-json").checked ? JSON.parse($("mcp-config").value) : formConfig();
      await mutate("save",{name:$("mcp-name").value,config});
      $("mcp-name").value=""; $("mcp-config").value=""; fill();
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
  window.addEventListener("gpt-project-selected", pickScope);
})();
