"use strict";
(() => {
  const agent = window.GPTAgent, ui = window.GPTSettings;
  const phases = {pre_tool:"도구 실행 전", post_tool:"도구 실행 후", before_finish:"완료 전"};
  const flags = {
    commands:"로컬 명령 실행", internet:"인터넷 연결", git_push:"Git push 허용",
    memory:"프로젝트 기억 사용", unattended:"승인 요청 자동 거절", auto_continue:"긴 작업 자동 계속",
  };
  const lines = text => text ? text.split("\n") : [];

  function field(label, value, type = "text") {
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

  ui.scopePanels({
    tab:"policy", label:"권한·실행", home:"policy-settings", page:"policy",
    mount(root, prefix, global) {
      root.innerHTML = `<div class="setting-card">
        <div class="setting-heading"><h4>실행 환경</h4><span class="setting-badge">${global ? "전역 기본값" : "프로젝트"}</span></div>
        <p class="setting-help">${global ? "프로젝트에서 따로 설정한 항목은 그 값을 우선합니다." : "이 프로젝트에서 지정한 값은 전역 기본값보다 우선합니다."}</p>
        <label class="setting-field"><span>환경 선택</span><select id="policy-backend"><option value="local">로컬</option><option value="container">컨테이너</option><option value="sandbox">Linux 샌드박스</option></select><small id="policy-isolation" class="setting-help"></small></label>
        ${global ? "" : `<label class="setting-field"><span>근거 수준</span><select id="policy-evidence-level"><option value="auto">자동</option><option value="strict">항상 엄격</option></select><small class="setting-help">자동은 작업 기록을 연결합니다. 항상 엄격은 출처나 인용을 확인하고 답변을 완료합니다.</small></label>`}
        <div id="policy-flags"></div>
        <p id="policy-immediate-status" class="setting-status" role="status"></p>
      </div>
      <form id="policy-form">
        <div id="policy-fields">
          <section class="setting-card">
            <div class="setting-heading"><h4>권한 규칙</h4><button type="button" id="policy-add-rule">규칙 추가</button></div>
            <p class="setting-help">위에서부터 먼저 일치하는 규칙을 적용합니다.</p>
            <p id="policy-rules-empty" class="setting-help" hidden>등록된 권한 규칙이 없습니다.</p>
            <div id="policy-rule-table" class="policy-rule-scroll" hidden tabindex="0" role="region" aria-label="권한 규칙 표">
              <table><thead><tr><th scope="col">도구</th><th scope="col">명령 패턴</th><th scope="col">인자 패턴</th><th scope="col">결정</th><th scope="col">순서</th></tr></thead><tbody id="policy-rules"></tbody></table>
            </div>
          </section>
          <section class="setting-card">
            <h4>완료 검사</h4>
            <label class="setting-field"><span>실행 파일</span><input id="policy-check-executable" placeholder="python"></label>
            <label class="setting-field"><span>명령 인자</span><textarea id="policy-check-args" rows="2"></textarea><small class="setting-help">한 줄에 하나씩 입력합니다.</small></label>
          </section>
          <section class="setting-card">
            <div class="setting-heading"><h4>실행 훅</h4><button type="button" id="policy-add-hook">훅 추가</button></div>
            <p class="setting-help">지정한 단계에서 실행할 명령을 추가합니다.</p>
            <div id="policy-hook-rows"></div>
          </section>
          <section class="setting-card">
            <h4>실행 한도</h4>
            <label class="setting-field"><span>컨테이너 이미지</span><input id="policy-image" placeholder="python:3.12-bookworm"></label>
            ${global ? "" : `<label class="setting-field"><span>추가 읽기 경로</span><textarea id="policy-read-paths" rows="2" spellcheck="false"></textarea><small class="setting-help">Linux 샌드박스에서 읽을 호스트 데이터 폴더입니다. 절대 경로를 한 줄에 하나씩 입력하세요. 비워 두면 추가로 허용하는 폴더가 없습니다.</small></label>`}
            <label class="setting-field"><span>저장소 지도 토큰</span><input id="policy-map-tokens" type="number" min="128" max="4096" required><small class="setting-help">작업 시작 시 전송하는 코드 정의의 예상 토큰 한도입니다.</small></label>
            <div class="settings-grid">
              <label class="setting-field"><span>작업 점검 간격</span><input id="policy-steps" type="number" min="1" max="100" required></label>
              <label class="setting-field"><span>전체 라운드 한도</span><input id="policy-total" type="number" min="1" max="1000" required></label>
            </div>
            <label class="setting-field"><span>단일 실행 추정 비용 한도 (USD · 선택)</span><input id="policy-cost-cap" type="number" min="0.01" max="10000" step="0.01" placeholder="비우면 무제한"><small class="setting-help">설정하면 단일 작업의 추정 비용이 이 금액에 도달할 때 안전하게 일시 정지합니다.</small></label>
          </section>
        </div>
        <section class="setting-card">
          <label class="setting-switch-row"><span>JSON 편집</span><input id="policy-json-toggle" type="checkbox" role="switch"></label>
          <textarea id="policy-json" aria-label="권한·실행 JSON" rows="9" spellcheck="false" hidden></textarea>
          <div class="setting-save" data-save-bar hidden><span>저장하지 않은 변경</span><button id="policy-save" data-variant="primary" type="submit">변경 저장</button></div>
          <p id="policy-status" class="setting-status" role="status"></p>
        </section>
      </form>`.replace(/id="/g, 'id="' + prefix);
      const $ = id => root.querySelector("#" + prefix + id);
      const form = $("policy-form");
      let projectId = null, saved = null, baseline = null, fetching = 0, busy = false;
      function status(id, text, error = false) {
        $(id).textContent = text; $(id).dataset.error = String(error);
      }
      function action(label, name, run, variant) {
        const button = ui.button(label, run, variant);
        button.setAttribute("aria-label", name);
        return button;
      }
      function updateRules() {
        const empty = !$("policy-rules").rows.length;
        $("policy-rules-empty").hidden = !empty;
        $("policy-rule-table").hidden = empty;
      }
      function addRule(rule = {}) {
        const row = document.createElement("tr");
        const inputs = [
          field("도구 패턴", rule.tool || "*"), field("명령 패턴", rule.command || "*"),
          field("인자 패턴", rule.arguments || "*"),
          select("권한 결정", {allow:"허용", ask:"승인 요청", deny:"거절"}, rule.decision || "ask"),
        ];
        for (const [index, input] of inputs.entries()) {
          const cell = row.insertCell();
          cell.dataset.label = ["도구", "명령 패턴", "인자 패턴", "결정"][index];
          cell.append(input);
        }
        const controls = row.insertCell(); controls.className = "policy-order";
        controls.append(action("↑","규칙 위로", () => {row.previousElementSibling?.before(row); draft.update();}),
          action("↓","규칙 아래로", () => {row.nextElementSibling?.after(row); draft.update();}),
          action("×","규칙 삭제", () => {row.remove(); updateRules(); draft.update();}, "danger"));
        $("policy-rules").append(row);
        updateRules();
        return inputs[0];
      }
      function addHook(phase = "pre_tool", hook = {}) {
        const row = document.createElement("div"); row.className = "policy-hook setting-fields-stack";
        const step = select("훅 단계", phases, phase), tool = field("훅 도구 패턴", hook.tool || "*");
        const executable = field("훅 실행 파일", hook.argv?.[0] || "");
        const args = document.createElement("textarea");
        args.rows = 2; args.setAttribute("aria-label", "훅 인자"); args.value = (hook.argv || []).slice(1).join("\n");
        const timeout = field("훅 시간 제한(초)", hook.timeout_seconds || 30, "number");
        timeout.min = 1; timeout.max = 120;
        for (const [label, input] of [["단계",step],["도구 패턴",tool],["실행 파일",executable],["인자 · 한 줄에 하나",args],["제한 시간(초)",timeout]]) {
          const wrapper = document.createElement("label");
          wrapper.className = "setting-field"; wrapper.append(document.createTextNode(label), input); row.append(wrapper);
        }
        row.dataset.command = hook.command || "*";
        row.dataset.arguments = hook.arguments || "*";
        const actions = document.createElement("div"); actions.className = "setting-actions";
        actions.append(ui.button("훅 삭제", () => {row.remove(); draft.update();}, "danger"));
        row.append(actions);
        $("policy-hook-rows").append(row);
        return step;
      }
      function fill(data) {
        $("policy-rules").replaceChildren();
        for (const rule of data.rules || []) addRule(rule);
        updateRules();
        const execution = data.execution || {}, check = execution.check_command || [];
        $("policy-check-executable").value = check[0] || "";
        $("policy-check-args").value = check.slice(1).join("\n");
        $("policy-hook-rows").replaceChildren();
        for (const [phase,hooks] of Object.entries(execution.hooks || {})) for (const hook of hooks) addHook(phase,hook);
        $("policy-image").value = execution.container_image || "";
        if (!global) $("policy-read-paths").value = (execution.sandbox_read_paths || []).join("\n");
        $("policy-map-tokens").value = execution.repo_map_tokens ?? 1024;
        $("policy-steps").value = execution.max_steps ?? "";
        $("policy-total").value = execution.max_total_steps ?? "";
        $("policy-cost-cap").value = execution.max_cost_usd ?? "";
        $("policy-json-toggle").checked = false;
        $("policy-json").hidden = true;
        $("policy-fields").hidden = false;
      }
      function immediate(data) {
        $("policy-backend").value = data.execution.backend;
        const backend = data.execution.backend, info = data.backend_status;
        const sandbox = $("policy-backend").querySelector('[value="sandbox"]');
        sandbox.disabled = info && !info.sandbox_available && backend !== "sandbox";
        const isolation = backend === "sandbox"
          ? info?.sandbox_available
            ? "bubblewrap · 프로젝트 쓰기 · 홈과 호스트 데이터 숨김 · " + (data.execution.internet ? "인터넷 허용" : "네트워크 차단")
            : info?.sandbox_reason
          : info && !info.sandbox_available ? info.sandbox_reason : "";
        $("policy-isolation").textContent = isolation || "";

        if (!global) $("policy-evidence-level").value = data.execution.evidence_level || "auto";
        for (const input of $("policy-flags").querySelectorAll("input")) input.checked = !!data.execution[input.value];
      }
      function structured() {
        const rules = [...$("policy-rules").rows].map(row => {
          const [tool, command, args, decision] = [...row.querySelectorAll("input, select")].map(input => input.value);
          return {tool, command, arguments:args, decision};
        });
        const hooks = {};
        for (const row of $("policy-hook-rows").children) {
          const [phase,tool,executable,args,timeout] = [...row.querySelectorAll("input, select,textarea")].map(input => input.value);
          (hooks[phase] ||= []).push({tool, argv:[executable, ...lines(args)], timeout_seconds:Number(timeout),
            command:row.dataset.command, arguments:row.dataset.arguments});
        }
        const check = $("policy-check-executable").value;
        return {rules, execution:{
          ...(!global && {sandbox_read_paths:lines($("policy-read-paths").value).map(path => path.trim()).filter(Boolean)}),
          hooks, check_command:check ? [check, ...lines($("policy-check-args").value)] : [],
          repo_map_tokens:Number($("policy-map-tokens").value), container_image:$("policy-image").value, max_steps:Number($("policy-steps").value), max_total_steps:Number($("policy-total").value),
          max_cost_usd:$("policy-cost-cap").value.trim() === "" ? null : Number($("policy-cost-cap").value),
        }};
      }
      const values = () => $("policy-json-toggle").checked ? JSON.parse($("policy-json").value) : structured();
      const draft = ui.track(form, {
        snapshot() { try { return values(); } catch { return $("policy-json").value; } },
        reset() {
          if (saved) fill(saved);
          status("policy-status", "");
        },
      });
      $("policy-add-rule").onclick = () => {addRule().focus(); draft.update();};
      $("policy-add-hook").onclick = () => {addHook().focus(); draft.update();};
      $("policy-json-toggle").onchange = () => {
        if ($("policy-json-toggle").checked) {
          $("policy-json").value = JSON.stringify(structured(), null, 2);
          $("policy-json").hidden = false; $("policy-fields").hidden = true;
        } else {
          try { fill(JSON.parse($("policy-json").value)); }
          catch (error) {
            $("policy-json-toggle").checked = true;
            status("policy-status", error.message, true);
          }
        }
        draft.update();
      };
      const fromProject = project => ({rules:project.config.permission_rules, execution:project.config});
      async function save(values, statusId) {
        if (busy || !saved) return null;
        busy = true;
        status(statusId, "저장 중…");
        const controls = [$("policy-save"), $("policy-backend"), ...$("policy-flags").querySelectorAll("input")];
        if (!global) controls.push($("policy-evidence-level"));
        for (const input of controls) input.disabled = true;
        try {
          const id = projectId;
          let response;
          if (global) response = await agent.api("/api/policy", values);
          else {
            const body = {project_id:projectId, ...values.execution};
            if (values.rules) body.permission_rules = values.rules;
            response = fromProject((await agent.api("/api/projects/config", body)).project);
            response.backend_status = saved.backend_status;
          }
          if (id !== projectId) return null;
          status(statusId, "저장됨");
          immediate(response);
          return response;
        } catch (error) {
          status(statusId, error.message, true);
          immediate(saved);
          return null;
        } finally {
          busy = false;
          for (const input of controls) input.disabled = false;
        }
      }
      async function apply(key, value) {
        const response = await save({execution:{[key]:value}}, "policy-immediate-status");
        if (response) saved = response;
      }
      for (const [key,label] of Object.entries(flags)) {
        const row = document.createElement("label"), input = document.createElement("input");
        row.className = "setting-switch-row"; input.type = "checkbox"; input.value = key;
        input.setAttribute("role", "switch");
        input.onchange = () => apply(key, input.checked);
        row.append(label,input); $("policy-flags").append(row);
      }
      $("policy-backend").onchange = event => apply("backend", event.target.value);
      if (!global) $("policy-evidence-level").onchange = event => apply("evidence_level", event.target.value);
      form.onsubmit = async event => {
        event.preventDefault();
        try {
          const edited = values(), changes = {};
          if (!Array.isArray(edited.rules) || typeof edited.execution !== "object" || !edited.execution) {
            throw Error("권한 규칙과 실행 설정 형식을 확인하세요.");
          }
          if (JSON.stringify(edited.rules) !== JSON.stringify(baseline.rules)) changes.rules = edited.rules;
          const execution = Object.fromEntries(Object.entries(edited.execution).filter(
            ([key,value]) => JSON.stringify(value) !== JSON.stringify(baseline.execution[key]),
          ));
          if (Object.keys(execution).length) changes.execution = execution;
          if (!Object.keys(changes).length) { draft.reset(); return; }
          const response = await save(changes, "policy-status");
          if (response) {
            saved = response;
            fill(saved);
            baseline = structured();
            draft.saved();
          }
        } catch (error) { status("policy-status", error.message, true); }
      };
      return {async open(id = null) {
        if (projectId === id && (busy || draft.dirty())) return;
        projectId = id;
        const ticket = ++fetching;
        try {
          let data;
          if (global) data = await agent.api("/api/policy");
          else {
            const [list, info] = await Promise.all([agent.api("/api/projects"),
              agent.api("/api/projects/backend?project_id=" + encodeURIComponent(id))]);
            data = {...fromProject(list.projects.find(project => project.id === id)), backend_status:info};
          }
          if (ticket === fetching) {
            saved = data;
            fill(data); immediate(data); baseline = structured(); draft.saved();
          }
        } catch (error) { status("policy-status", error.message, true); }
      }};
    },
  });
})();
