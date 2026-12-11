"use strict";
(() => {
  const agent = window.GPTAgent, ui = window.GPTSettings;
  ui.scopePanels({
    tab:"mcp", label:"MCP 서버", home:"mcp-settings",
    mount(root, prefix, global) {
      root.innerHTML = `<div class="setting-card">
        <div class="setting-heading"><h4>MCP 서버</h4><span class="setting-badge">${global ? "전역" : "프로젝트"}</span></div>
        <div class="setting-actions"><button id="mcp-new" type="button">서버 추가</button><button id="mcp-import-button" type="button">TOML 가져오기</button></div>
        <p id="mcp-status" class="setting-status" role="status"></p>
      </div>
      <form id="mcp-edit" class="setting-card" hidden>
        <div class="setting-heading"><h4 id="mcp-edit-heading">서버 설정</h4><button id="mcp-cancel" type="button">편집 닫기</button></div>
        <label class="setting-field"><span>서버 이름</span><input id="mcp-name" required autocomplete="off" pattern="[A-Za-z0-9_\\-]{1,64}"></label>
        <div id="mcp-fields" class="setting-fields-stack">
          <label class="setting-field"><span>연결 방식</span><select id="mcp-transport" data-ignore-dirty><option value="stdio">표준 입출력 (stdio)</option><option value="http">HTTP</option></select></label>
          <div id="mcp-stdio" class="setting-fields-stack">
            <label class="setting-field"><span>실행 명령</span><input id="mcp-command" autocomplete="off"></label>
            <label class="setting-field"><span>명령 인자</span><textarea id="mcp-args" rows="3" spellcheck="false"></textarea><small class="setting-help">한 줄에 하나씩 입력합니다.</small></label>
            <label class="setting-field"><span>작업 폴더</span><input id="mcp-cwd" placeholder="." autocomplete="off"></label>
            <div id="mcp-env"></div>
            <p class="setting-help" id="mcp-saved-env"></p>
            <p class="setting-help">새 환경 변수를 저장하면 기존 변수 목록을 교체합니다.</p>
            <div class="setting-actions"><button id="mcp-add-env" type="button">환경 변수 추가</button><button id="mcp-clear-env" data-variant="danger" type="button" hidden>환경 변수 삭제</button></div>
          </div>
          <div id="mcp-http" class="setting-fields-stack" hidden>
            <label class="setting-field"><span>서버 주소</span><input id="mcp-url" type="url" placeholder="https://…" autocomplete="off"></label>
            <label class="setting-field"><span>인증 토큰</span><input id="mcp-token" type="password" autocomplete="new-password"></label>
            <div class="setting-actions"><button id="mcp-clear-token" data-variant="danger" type="button" hidden>인증 토큰 삭제</button></div>
          </div>
          <label class="setting-field"><span>도구 권한</span><select id="mcp-permission"><option value="ask">승인 요청</option><option value="auto">허용</option><option value="deny">거절</option></select></label>
          <label class="setting-switch-row"><span>서버 활성화</span><input id="mcp-enabled" type="checkbox" role="switch" checked></label>
          <label class="setting-switch-row"><span>신뢰한 서버<small id="mcp-trust-help">계획 모드는 신뢰한 서버가 읽기 전용으로 표시한 도구만 사용합니다.</small></span><input id="mcp-trusted" type="checkbox" role="switch" aria-describedby="mcp-trust-help"></label>
        </div>
        <label class="setting-switch-row"><span>JSON 편집</span><input id="mcp-json" type="checkbox" role="switch"></label>
        <textarea id="mcp-config" aria-label="MCP 설정 JSON" rows="6" spellcheck="false" hidden></textarea>
        <p id="mcp-edit-status" class="setting-status" role="status"></p>
        <div class="setting-save" data-save-bar hidden><span>저장하지 않은 서버 설정</span><button data-variant="primary" type="submit">서버 설정 저장</button></div>
      </form>
      <form id="mcp-import" class="setting-card" hidden>
        <div class="setting-heading"><h4>TOML 가져오기</h4><button id="mcp-cancel-import" type="button">가져오기 닫기</button></div>
        <label class="setting-field"><span>설정 파일</span><input id="mcp-toml" type="file" accept=".toml" required></label>
        <p class="setting-help">가져온 서버는 신뢰하지 않은 상태로 등록됩니다.</p>
        <p id="mcp-import-status" class="setting-status" role="status"></p>
        <div class="setting-save" data-save-bar hidden><span>가져올 설정 파일</span><button data-variant="primary" type="submit">서버 가져오기</button></div>
      </form>
      <div id="mcp-servers"></div>`.replace(/(id|aria-describedby)="/g, '$1="' + prefix);
      const $ = id => root.querySelector("#" + prefix + id);
      let projectId = null, ticket = 0, advanced = {}, original = {}, storedCredentials = false;
      let removeEnv = false, removeToken = false, busy = false;
      const scope = () => global ? {scope:"global"} : {scope:"project", project_id:projectId};
      const form = $("mcp-edit"), importer = $("mcp-import");
      function report(id, text, error = false) {
        $(id).textContent = text; $(id).dataset.error = String(error);
      }
      function transport() {
        const http = $("mcp-transport").value === "http";
        $("mcp-http").hidden = !http;
        $("mcp-stdio").hidden = http;
      }
      function addEnv(name = "", value = "") {
        const row = document.createElement("div");
        row.className = "settings-fields";
        const key = document.createElement("input"), secret = document.createElement("input");
        key.setAttribute("aria-label", "환경 변수 이름"); key.placeholder = "변수 이름"; key.value = name;
        secret.setAttribute("aria-label", "환경 변수 비밀값"); secret.type = "password"; secret.autocomplete = "new-password"; secret.value = value;
        row.append(key, secret, ui.button("행 제거", () => { row.remove(); draft.update(); }, "danger"));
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
        $("mcp-env").replaceChildren();
        for (const [key,value] of Object.entries(env || {})) addEnv(key,value);
        $("mcp-saved-env").textContent = env_names?.length ? "저장된 변수 · " + env_names.join(", ") : "";
        $("mcp-clear-env").hidden = !env_names?.length;
        $("mcp-clear-token").hidden = !storedCredentials;
        $("mcp-json").checked = false;
        $("mcp-config").value = "";
        $("mcp-config").hidden = true; $("mcp-fields").hidden = false;
        $("mcp-url").disabled = false;
        transport();
      }
      function settings() {
        const config = {...advanced, enabled:$("mcp-enabled").checked, trusted:$("mcp-trusted").checked,
          permission:$("mcp-permission").value};
        if ($("mcp-transport").value === "http") {
          config.url = $("mcp-url").value.trim();
          if ($("mcp-token").value || removeToken) config.bearer_token = $("mcp-token").value;
        } else {
          config.command = $("mcp-command").value.trim();
          config.args = $("mcp-args").value ? $("mcp-args").value.split("\n") : [];
          if ($("mcp-cwd").value) config.cwd = $("mcp-cwd").value;
          const env = Object.create(null);
          for (const row of $("mcp-env").children) {
            const [key,secret] = row.querySelectorAll("input");
            if (key.value.trim()) env[key.value.trim()] = secret.value;
          }
          if (Object.keys(env).length || removeEnv) config.env = env;
        }
        return config;
      }
      function snapshot() {
        if (!$("mcp-json").checked) return [$("mcp-name").value, settings()];
        try { return [$("mcp-name").value, JSON.parse($("mcp-config").value)]; }
        catch { return [$("mcp-name").value, $("mcp-config").value]; }
      }
      function reset() {
        removeEnv = removeToken = false;
        $("mcp-name").value = original.name || "";
        $("mcp-name").readOnly = !!original.name;
        fill(original.config);
        report("mcp-edit-status", "");
      }
      const draft = ui.track(form, {snapshot, reset});
      const importDraft = ui.track(importer);
      async function edit(server) {
        if (!await ui.discard(root)) return;
        original = server || {};
        storedCredentials = !!server?.credentials_stored;
        draft.reset();
        form.hidden = false;
        importer.hidden = true;
        form.querySelector(server ? '[id$="mcp-transport"]' : '[id$="mcp-name"]').focus();
      }
      $("mcp-new").onclick = () => edit();
      $("mcp-cancel").onclick = async () => { if (await ui.discard(form)) form.hidden = true; };
      $("mcp-import-button").onclick = async () => {
        if (!await ui.discard(root)) return;
        importer.hidden = false; form.hidden = true; $("mcp-toml").focus();
      };
      $("mcp-cancel-import").onclick = async () => { if (await ui.discard(importer)) importer.hidden = true; };
      $("mcp-transport").onchange = transport;
      $("mcp-add-env").onclick = () => { addEnv(); $("mcp-env").lastElementChild.querySelector("input").focus(); };
      $("mcp-clear-env").onclick = async () => {
        if (await ui.confirm("환경 변수 삭제", "변경을 저장하면 이 서버의 환경 변수가 삭제됩니다.")) {
          removeEnv = true; $("mcp-env").replaceChildren(); draft.update();
          report("mcp-edit-status", "변경을 저장하면 삭제됩니다.");
        }
      };
      $("mcp-clear-token").onclick = async () => {
        if (await ui.confirm("인증 토큰 삭제", "변경을 저장하면 이 서버의 인증 토큰이 삭제됩니다.")) {
          removeToken = true; $("mcp-token").value = ""; draft.update();
          report("mcp-edit-status", "변경을 저장하면 삭제됩니다.");
        }
      };
      $("mcp-json").onchange = () => {
        if ($("mcp-json").checked) {
          $("mcp-config").value = JSON.stringify(settings(), null, 2);
          $("mcp-config").hidden = false; $("mcp-fields").hidden = true; $("mcp-url").disabled = true;
        } else {
          try {
            const config = JSON.parse($("mcp-config").value);
            removeEnv = !!config.env && !Object.keys(config.env).length;
            removeToken = config.bearer_token === "";
            fill({...config, env_names:original.config?.env_names});
          } catch (error) { $("mcp-json").checked = true; report("mcp-edit-status", error.message, true); }
        }
        draft.update();
      };

      function render(servers) {
        if (!global) window.GPTWorkspace.guide?.("mcp",!servers.length);
        const list = $("mcp-servers");
        list.replaceChildren();
        if (!servers.length) {
          const empty = document.createElement("p"); empty.className = "setting-help";
          empty.textContent = "등록된 MCP 서버가 없습니다."; list.append(empty);
        }
        for (const server of servers) {
          const {name, config, status, protocol, tools, inherits, note, logs} = server;
          const card = document.createElement("section"), header = document.createElement("div");
          card.className = "setting-card"; card.dataset.server = name; header.className = "setting-heading";
          const title = document.createElement("h4"), state = document.createElement("span");
          title.textContent = name; state.className = "setting-badge";
          const labels = {ready:"연결됨", connected:"연결됨", idle:"대기 중", disabled:"비활성", error:"연결 실패"};
          state.textContent = labels[status] || "연결 상태 확인 필요";
          state.dataset.connected = String(status === "ready" || status === "connected");
          header.append(title,state);
          const description = document.createElement("p");
          description.className = "setting-help";
          description.textContent = [config.url ? "HTTP" : "표준 입출력", protocol,
            config.trusted ? "신뢰한 서버" : "신뢰하지 않은 서버", inherits ? "상속됨" : ""].filter(Boolean).join(" · ");
          card.append(header,description);
          if (tools.length) {
            const names = document.createElement("ul"); names.className = "setting-list";
            for (const tool of tools) {
              const row = document.createElement("li"); row.textContent = tool.name + (tool.description ? " · " + tool.description : "");
              names.append(row);
            }
            card.append(names);
          }
          if (note || logs) {
            const message = document.createElement("pre");
            message.className = "agent-log"; message.textContent = [note,logs].filter(Boolean).join("\n"); card.append(message);
          }
          const controls = document.createElement("div"); controls.className = "setting-actions";
          const test = ui.button("연결 시험", () => mutate({action:"refresh", name}));
          test.disabled = !config.enabled;
          if (test.disabled) {
            test.title = "서버를 활성화한 뒤에 시험할 수 있습니다.";
            const reason = document.createElement("small"); reason.className = "setting-help"; reason.textContent = test.title;
            controls.append(test, reason);
          } else controls.append(test);
          if (!inherits) {
            controls.append(ui.button(config.enabled ? "비활성화" : "활성화", () => mutate({action:"toggle", name, enabled:!config.enabled})),
              ui.button("서버 편집", () => edit(server)), ui.button("서버 삭제", async () => {
                if (await ui.confirm("MCP 서버 삭제", name + " 서버 설정을 삭제할까요?")) await mutate({action:"remove", name});
              }, "danger"));
          }
          card.append(controls); list.append(card);
        }
      }
      async function mutate(body, feedback = "mcp-status") {
        if (busy) return false;
        busy = true;
        const id = projectId;
        try {
          report(feedback, body.action === "refresh" ? "연결 확인 중…" : "저장 중…");
          const result = await agent.api("/api/mcp", {...scope(), ...body});
          if (id !== projectId) return false;
          render(result.servers);
          report(feedback, body.action === "refresh" ? "서버 목록에서 연결 결과를 확인할 수 있습니다." : "저장됨");
          return true;
        } catch (error) { report(feedback, error.message, true); return false; }
        finally { busy = false; }
      }
      form.onsubmit = async event => {
        event.preventDefault();
        try {
          const config = $("mcp-json").checked ? JSON.parse($("mcp-config").value) : settings();
          if (await mutate({action:"save", name:$("mcp-name").value, config}, "mcp-edit-status")) {
            original = {}; storedCredentials = false; draft.reset(); form.hidden = true; report("mcp-status", "저장됨");
          }
        } catch (error) { report("mcp-edit-status", error.message, true); }
      };
      importer.onsubmit = async event => {
        event.preventDefault();
        const file = $("mcp-toml").files[0];
        if (file.size > 250000) { report("mcp-import-status", "TOML 파일 크기를 확인하세요.", true); return; }
        try {
          if (await mutate({action:"import", toml:await file.text()}, "mcp-import-status")) {
            importDraft.reset(); importer.hidden = true; report("mcp-status", "가져왔습니다.");
          }
        } catch (error) { report("mcp-import-status", error.message, true); }
      };
      return {async open(id = null) {
        if (id !== projectId) {
          projectId = id;
          original = {}; storedCredentials = false; draft.reset(); importDraft.reset();
          form.hidden = importer.hidden = true;
          $("mcp-servers").replaceChildren();
        }
        const request = ++ticket;
        try {
          const {servers} = await agent.api("/api/mcp?" + new URLSearchParams(scope()));
          if (request === ticket && !busy) render(servers);
        } catch (error) { report("mcp-status", error.message, true); }
      }};
    },
  });
})();
