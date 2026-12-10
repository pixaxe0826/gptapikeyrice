"use strict";
(() => {
  const agent = window.GPTAgent, workspace = window.GPTWorkspace, $ = id => document.getElementById(id);
  const button = document.createElement("button");
  button.className = "icon-button"; button.id = "agent-project-settings"; button.type = "button";
  button.title = "권한·실행 설정"; button.setAttribute("aria-label", button.title); button.textContent = "⚙";
  $("agent-refresh").before(button);
  const dialog = document.createElement("dialog");
  dialog.className = "agent-project-dialog"; dialog.id = "agent-policy-dialog";
  dialog.setAttribute("aria-labelledby", "agent-policy-title");
  dialog.innerHTML = `<form id="agent-policy-form">
    <div class="dialog-heading"><h2 id="agent-policy-title">권한·실행 설정</h2><button id="agent-policy-close" class="icon-button" type="button" aria-label="닫기">×</button></div>
    <label>적용 범위 <select id="policy-scope"><option value="global">전역</option><option value="project">현재 프로젝트</option></select></label>
    <div id="project-policy-fields" hidden>
      <label><input id="agent-policy-commands" type="checkbox"> 로컬 명령 실행</label>
      <label><input id="agent-policy-internet" type="checkbox"> 인터넷 연결</label>
      <label><input id="agent-policy-push" type="checkbox"> Git push 허용</label>
      <label><input id="agent-policy-memory" type="checkbox"> 프로젝트 기억 사용</label>
      <label><input id="agent-policy-auto" type="checkbox"> 긴 작업 자동 계속</label>
      <label><span id="agent-policy-steps-label">작업 점검 간격</span><input id="agent-policy-steps" type="number" min="1" max="100"></label>
      <label id="agent-policy-total-row">전체 라운드 한도 <input id="agent-policy-total" type="number" min="1" max="1000"></label>
      <label>명령 실행 환경 <select id="agent-policy-backend"><option value="local">로컬</option><option value="container">컨테이너</option></select></label>
      <p id="agent-policy-isolation" class="field-hint"></p>
      <label>컨테이너 이미지 <input id="agent-policy-image" placeholder="python:3.12-bookworm"></label>
      <label><input id="agent-policy-unattended" type="checkbox"> 승인 요청 즉시 거절</label>
      <fieldset><legend>완료 검사 명령</legend>
        <label>실행 파일 <input id="policy-check-executable" placeholder="python"></label>
        <label>인자 · 한 줄에 하나<textarea id="policy-check-args" rows="2"></textarea></label>
      </fieldset>
      <fieldset><legend>프로젝트 훅</legend><div id="policy-hook-rows"></div><button type="button" id="policy-add-hook">훅 추가</button></fieldset>
    </div>
    <fieldset id="policy-rule-fields"><legend>권한 규칙</legend>
      <p class="field-hint">위에서부터 먼저 일치하는 규칙을 적용합니다.</p>
      <div class="policy-rule-scroll"><table><thead><tr><th>도구</th><th>명령 패턴</th><th>인자 패턴</th><th>결정</th><th>순서</th></tr></thead><tbody id="policy-rules"></tbody></table></div>
      <button type="button" id="policy-add-rule">규칙 추가</button>
    </fieldset>
    <label><input id="policy-json-toggle" type="checkbox"> JSON 편집</label>
    <textarea id="policy-json" aria-label="권한·실행 JSON" rows="8" spellcheck="false" hidden></textarea>
    <p id="policy-error" class="field-hint" role="alert"></p>
    <button id="policy-save" class="primary-button">설정 저장</button>
  </form>`;
  document.body.append(dialog);
  let project = null, currentScope = "global", generation = 0;
  const phases = {pre_tool:"도구 실행 전", post_tool:"도구 실행 후", before_finish:"완료 전"};
  const flags = {commands:"commands", internet:"internet", git_push:"push", memory:"memory", unattended:"unattended", auto_continue:"auto"};
  const lines = text => text ? text.split("\n") : [];
  function input(label, value, type = "text") {
    const element = document.createElement("input");
    element.type = type; element.value = value; element.setAttribute("aria-label", label);
    return element;
  }
  function select(label, options, value) {
    const element = document.createElement("select");
    element.setAttribute("aria-label", label);
    for (const [key, text] of Object.entries(options)) element.add(new Option(text, key));
    element.value = value;
    return element;
  }
  function action(label, title, work) {
    const element = document.createElement("button");
    element.type = "button"; element.textContent = label; element.setAttribute("aria-label", title);
    element.onclick = work;
    return element;
  }
  function addRule(rule = {}) {
    const row = document.createElement("tr");
    const fields = [
      input("도구 패턴", rule.tool || "*"), input("명령 패턴", rule.command || "*"),
      input("인자 패턴", rule.arguments || "*"),
      select("권한 결정", {allow:"허용", ask:"승인 요청", deny:"거절"}, rule.decision || "ask"),
    ];
    for (const field of fields) row.insertCell().append(field);
    const controls = row.insertCell(); controls.className = "policy-order";
    controls.append(action("↑","규칙 위로",()=>row.previousElementSibling?.before(row)),
      action("↓","규칙 아래로",()=>row.nextElementSibling?.after(row)),
      action("×","규칙 삭제",()=>row.remove()));
    $("policy-rules").append(row);
  }
  function addHook(phase = "pre_tool", hook = {}) {
    const row = document.createElement("div"); row.className = "policy-hook";
    const step = select("훅 단계", phases, phase), tool = input("훅 도구 패턴", hook.tool || "*");
    const executable = input("훅 실행 파일", hook.argv?.[0] || "");
    const args = document.createElement("textarea");
    args.rows = 2; args.setAttribute("aria-label", "훅 인자"); args.value = (hook.argv || []).slice(1).join("\n");
    const timeout = input("훅 시간 제한(초)", hook.timeout_seconds || 30, "number");
    timeout.min = 1; timeout.max = 120;
    for (const [label, field] of [["단계",step],["도구 패턴",tool],["실행 파일",executable],["인자 · 한 줄에 하나",args],["제한 시간(초)",timeout]]) {
      const wrapper = document.createElement("label");
      wrapper.append(document.createTextNode(label),field); row.append(wrapper);
    }
    row.dataset.command = hook.command || "*";
    row.dataset.arguments = hook.arguments || "*";
    row.append(action("훅 삭제","훅 삭제",()=>row.remove()));
    $("policy-hook-rows").append(row);
  }
  function fill(data) {
    $("policy-rules").replaceChildren();
    for (const rule of data.rules || data.permission_rules || []) addRule(rule);
    if (currentScope === "project") {
      const check = data.check_command || [];
      $("policy-check-executable").value = check[0] || "";
      $("policy-check-args").value = check.slice(1).join("\n");
      $("policy-hook-rows").replaceChildren();
      for (const [phase, hooks] of Object.entries(data.hooks || {})) for (const hook of hooks) addHook(phase, hook);
    }
    $("policy-json-toggle").checked = false; $("policy-json").hidden = true;
    $("policy-rule-fields").hidden = false; $("project-policy-fields").hidden = currentScope !== "project";
  }
  function structured() {
    const rules = [...$("policy-rules").rows].map(row => {
      const [tool, command, args, decision] = [...row.querySelectorAll("input, select")].map(field => field.value);
      return {tool, command, arguments:args, decision};
    });
    if (currentScope === "global") return {rules};
    const hooks = {};
    for (const row of $("policy-hook-rows").children) {
      const [phase, tool, executable, args, timeout] = [...row.querySelectorAll("input, select, textarea")].map(field => field.value);
      (hooks[phase] ||= []).push({tool, argv:[executable, ...lines(args)], timeout_seconds:Number(timeout),
        command:row.dataset.command, arguments:row.dataset.arguments});
    }
    const executable = $("policy-check-executable").value;
    return {permission_rules:rules, hooks, check_command:executable ? [executable, ...lines($("policy-check-args").value)] : []};
  }
  function limitMode() {
    const automatic = $("agent-policy-auto").checked;
    $("agent-policy-steps-label").textContent = automatic ? "작업 점검 간격" : "모델 라운드 한도";
    $("agent-policy-total-row").hidden = !automatic;
  }
  async function load() {
    const ticket = ++generation, scope = $("policy-scope").value;
    $("policy-save").disabled = true; $("policy-error").textContent = "";
    try {
      const data = scope === "global" ? await agent.api("/api/policy") : project?.config;
      if (ticket !== generation || !data) return;
      currentScope = scope;
      fill(data);
      if (scope === "project") {
        for (const [key, suffix] of Object.entries(flags)) $("agent-policy-" + suffix).checked = data[key];
        $("agent-policy-steps").value = data.max_steps;
        $("agent-policy-total").value = data.max_total_steps;
        $("agent-policy-backend").value = data.backend;
        $("agent-policy-image").value = data.container_image;
        limitMode();
        const info = await agent.api("/api/projects/backend?project_id=" + encodeURIComponent(project.id));
        if (ticket === generation) $("agent-policy-isolation").textContent = [info.isolation,info.container_engine].filter(Boolean).join(" · ");
      }
      if (ticket === generation) $("policy-save").disabled = false;
    } catch (error) { $("policy-error").textContent = error.message; }
  }
  button.onclick = async () => {
    if (workspace.projectId && project?.id !== workspace.projectId) await workspace.refresh();
    $("policy-scope").querySelector('[value="project"]').disabled = !project;
    $("policy-scope").value = project ? "project" : "global";
    dialog.showModal(); load();
  };
  $("agent-policy-close").onclick = () => dialog.close();
  $("policy-scope").onchange = load;
  $("policy-add-rule").onclick = () => addRule();
  $("policy-add-hook").onclick = () => addHook();
  $("agent-policy-auto").onchange = limitMode;
  $("policy-json-toggle").onchange = () => {
    if ($("policy-json-toggle").checked) {
      $("policy-json").value = JSON.stringify(structured(), null, 2);
      $("policy-json").hidden = false; $("policy-rule-fields").hidden = true; $("project-policy-fields").hidden = true;
    } else {
      try { fill(JSON.parse($("policy-json").value)); }
      catch (error) { $("policy-json-toggle").checked = true; $("policy-error").textContent = error.message; }
    }
  };
  $("agent-policy-form").onsubmit = async event => {
    event.preventDefault();
    if ($("policy-save").disabled) return;
    $("policy-save").disabled = true; $("policy-error").textContent = "";
    try {
      const values = $("policy-json-toggle").checked ? JSON.parse($("policy-json").value) : structured();
      if (currentScope === "global") await agent.api("/api/policy", {rules:values.rules});
      else {
        const config = Object.fromEntries(Object.entries(flags).map(([key,suffix])=>[key,$("agent-policy-"+suffix).checked]));
        const result = await agent.api("/api/projects/config", {
          ...config, ...values, project_id:project.id,
          max_steps:Number($("agent-policy-steps").value), max_total_steps:Number($("agent-policy-total").value),
          backend:$("agent-policy-backend").value, container_image:$("agent-policy-image").value.trim(),
        });
        project = result.project;
        workspace.refresh();
      }
      dialog.close();
    } catch (error) { $("policy-error").textContent = error.message; }
    finally { $("policy-save").disabled = false; }
  };
  window.addEventListener("gpt-project-selected", event => { project = event.detail.project; });
})();
