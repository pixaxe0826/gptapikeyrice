/* Local AI Server (V100 / VoltaXceed / vLLM / llama.cpp / Ollama) settings card. */
"use strict";
(() => {
  const $ = (id) => document.getElementById(id);
  const agent = window.GPTAgent;
  const ui = window.GPTSettings;
  const host = $("provider-keys");
  if (!host) return;

  const form = document.createElement("form");
  form.id = "local-ai-form";
  form.className = "setting-card";
  form.autocomplete = "off";
  form.innerHTML = `
    <div class="setting-heading">
      <h4>로컬 AI 서버 (OpenAI 호환 · SSH 터널)</h4>
      <span id="local-ai-badge" class="setting-badge">미연결</span>
    </div>
    <p class="setting-help">같은 망의 V100 GPU 서버(VoltaXceed-Dense, vLLM, llama.cpp, Ollama 등)에 SSH 터널 또는 내부 LAN으로 연결합니다. 모델은 <code>local/모델명</code>으로 표시되며 비용은 $0.00으로 집계됩니다.</p>
    <label class="setting-switch-row">
      <span>로컬 AI 서버 활성화<small>켜면 모델 선택 목록에 Local AI 모델이 표시됩니다.</small></span>
      <input id="local-ai-enabled" type="checkbox" role="switch">
    </label>
    <div class="settings-grid">
      <label class="setting-field" for="local-ai-name">
        <span>서버 이름</span>
        <input id="local-ai-name" maxlength="80" placeholder="예: 로컬 V100 서버">
      </label>
      <label class="setting-field" for="local-ai-api-mode">
        <span>API 프로토콜</span>
        <select id="local-ai-api-mode">
          <option value="chat_completions">Chat Completions (/v1/chat/completions · 권장)</option>
          <option value="responses">Responses (/v1/responses)</option>
        </select>
      </label>
    </div>
    <label class="setting-field" for="local-ai-url">
      <span>서버 주소 (Base URL)</span>
      <input id="local-ai-url" type="url" maxlength="1024" spellcheck="false" placeholder="http://127.0.0.1:8000/v1" required>
      <small class="setting-help">SSH 터널 사용 시 <code>http://127.0.0.1:포트/v1</code>, 같은 스위치 직접 통신 시 <code>http://192.168.x.y:포트/v1</code></small>
    </label>
    <label class="setting-field" for="local-ai-key">
      <span>API 키 / Bearer 토큰 (선택)</span>
      <input id="local-ai-key" type="password" autocomplete="new-password" spellcheck="false" maxlength="512" placeholder="인증이 필요 없으면 비워 두세요">
      <small id="local-ai-key-hint" class="setting-help">저장된 키 없음 (인증 없이 요청)</small>
    </label>
    <div class="settings-grid">
      <label class="setting-field" for="local-ai-ctx">
        <span>컨텍스트 창 (토큰)</span>
        <input id="local-ai-ctx" type="number" min="2048" max="1048576" step="1024" value="32768">
      </label>
      <label class="setting-field" for="local-ai-timeout">
        <span>요청 타임아웃 (초)</span>
        <input id="local-ai-timeout" type="number" min="15" max="1800" step="15" value="300">
      </label>
    </div>
    <label class="setting-field" for="local-ai-default-model">
      <span>기본 모델 ID (선택 · /models 미지원 시 폴백)</span>
      <input id="local-ai-default-model" maxlength="120" spellcheck="false" placeholder="예: VoltaXceed-Dense-32B">
    </label>
    <label class="setting-switch-row">
      <span>도구 호출(Tool Calling) 허용<small>파일 읽기·수정·명령 실행 등 에이전트 도구를 로컬 모델에 제공합니다.</small></span>
      <input id="local-ai-tools" type="checkbox" role="switch" checked>
    </label>
    <label class="setting-switch-row">
      <span>로컬 경량 도구 모드<small>핵심 코딩·파일·명령·LSP 도구만 선별 전송해 로컬 모델의 툴콜 정확도와 속도를 높입니다.</small></span>
      <input id="local-ai-light-tools" type="checkbox" role="switch" checked>
    </label>
    <label class="setting-switch-row">
      <span>reasoning_effort 파라미터 전달<small>로컬 엔진이 OpenAI reasoning_effort 필드를 지원할 때만 켜세요.</small></span>
      <input id="local-ai-reasoning" type="checkbox" role="switch">
    </label>
    <hr style="border:0;border-top:1px solid var(--border);margin:10px 0;">
    <div class="setting-heading" style="margin-bottom:4px;">
      <h4>온디맨드 모델 로딩 (odyssey → V100)</h4>
    </div>
    <p class="setting-help">필요할 때 odyssey에서 V100 서버로 신호를 보내 특정 모델을 로딩하고, 준비가 완료되면 프롬프트 입력창을 자동으로 활성화합니다.</p>
    <label class="setting-switch-row">
      <span>온디맨드 모델 로딩 사용<small>로컬 모델이 V100에 준비될 때까지 입력창을 잠그고 로딩 완료 시 자동 해제합니다.</small></span>
      <input id="local-ai-ondemand" type="checkbox" role="switch">
    </label>
    <div id="local-ai-ondemand-fields" hidden>
      <label class="setting-switch-row">
        <span>모델 선택 시 자동 로딩 신호 전송<small>미로딩 모델을 선택하면 자동으로 V100에 로딩 신호를 보냅니다.</small></span>
        <input id="local-ai-autoload" type="checkbox" role="switch" checked>
      </label>
      <label class="setting-field" for="local-ai-catalog">
        <span>로딩 가능 모델 카탈로그 (한 줄에 하나)</span>
        <textarea id="local-ai-catalog" rows="3" spellcheck="false" placeholder="VoltaXceed-Dense-32B|65536&#10;Qwen3-32B-FP16|32768"></textarea>
        <small class="setting-help">V100이 대기 상태여도 모델 선택 목록에 표시됩니다. <code>모델ID|컨텍스트</code> 형식으로 모델별 컨텍스트 지정 가능.</small>
      </label>
      <div class="settings-grid">
        <label class="setting-field" for="local-ai-loader-mode">
          <span>신호 전송 방식</span>
          <select id="local-ai-loader-mode">
            <option value="ssh">SSH 명령 실행 (odyssey → V100 · 권장)</option>
            <option value="http">HTTP 제어 API 호출 (SSH 터널 / LAN)</option>
            <option value="poll_only">준비 상태만 감지 (수동 기동)</option>
          </select>
        </label>
        <label class="setting-field" for="local-ai-load-timeout">
          <span>로딩 대기 한도 (초)</span>
          <input id="local-ai-load-timeout" type="number" min="15" max="1800" step="15" value="300">
        </label>
      </div>
      <div id="local-ai-ssh-fields">
        <div class="settings-grid">
          <label class="setting-field" for="local-ai-ssh-target">
            <span>SSH 대상 (별칭 또는 user@IP)</span>
            <input id="local-ai-ssh-target" maxlength="160" spellcheck="false" placeholder="예: v100 또는 user@192.168.0.50">
          </label>
          <label class="setting-field" for="local-ai-ssh-port">
            <span>SSH 포트</span>
            <input id="local-ai-ssh-port" type="number" min="1" max="65535" value="22">
          </label>
        </div>
        <label class="setting-field" for="local-ai-ssh-identity">
          <span>SSH 키 파일 경로 (선택)</span>
          <input id="local-ai-ssh-identity" maxlength="512" spellcheck="false" placeholder="비우면 odyssey 기본 ~/.ssh 설정 사용">
        </label>
        <label class="setting-field" for="local-ai-ssh-load-cmd">
          <span>모델 로드 명령 (<code>{model}</code> 자동 치환)</span>
          <input id="local-ai-ssh-load-cmd" maxlength="1024" spellcheck="false" placeholder="예: /usr/local/bin/v100-load.sh {model}">
        </label>
        <label class="setting-field" for="local-ai-ssh-unload-cmd">
          <span>모델 언로드 명령 (선택 · VRAM 해제)</span>
          <input id="local-ai-ssh-unload-cmd" maxlength="1024" spellcheck="false" placeholder="예: /usr/local/bin/v100-unload.sh">
        </label>
      </div>
      <div id="local-ai-http-fields" hidden>
        <label class="setting-field" for="local-ai-control-url">
          <span>로드 제어 URL (POST JSON)</span>
          <input id="local-ai-control-url" type="url" maxlength="1024" spellcheck="false" placeholder="예: http://127.0.0.1:8001/load">
          <small class="setting-help"><code>{"action":"load","model":"..."}</code> 전송 · 저장된 로컬 API 키가 있으면 Bearer 헤더 자동 첨부</small>
        </label>
        <label class="setting-field" for="local-ai-control-unload-url">
          <span>언로드 제어 URL (선택)</span>
          <input id="local-ai-control-unload-url" type="url" maxlength="1024" spellcheck="false" placeholder="비우면 로드 URL로 action=unload 전송">
        </label>
      </div>
    </div>
    <div class="setting-actions">
      <button id="local-ai-test" type="button">연결 테스트</button>
      <button id="local-ai-save" type="submit" data-variant="primary">로컬 서버 저장</button>
      <button id="local-ai-clear-key" type="button" hidden>저장된 키 삭제</button>
      <button id="local-ai-delete" type="button" data-variant="danger" hidden>연결 해제</button>
    </div>
    <p id="local-ai-status" class="setting-status" role="status"></p>
    <details class="local-ai-ssh-guide" style="margin-top:8px;">
      <summary class="setting-help" style="cursor:pointer;">SSH 터널 연결 예시 (odyssey ↔ 로컬 V100 서버)</summary>
      <pre id="local-ai-ssh-snippet" class="agent-log" style="margin-top:6px;font-size:12px;"></pre>
    </details>
  `;
  host.append(form);

  const statusEl = $("local-ai-status");
  const badgeEl = $("local-ai-badge");
  let loadedState = null;

  function syncLoaderVisibility() {
    const on = $("local-ai-ondemand").checked;
    const mode = $("local-ai-loader-mode").value;
    $("local-ai-ondemand-fields").hidden = !on;
    $("local-ai-ssh-fields").hidden = !on || mode !== "ssh";
    $("local-ai-http-fields").hidden = !on || mode !== "http";
  }

  function formatCatalog(items) {
    if (!Array.isArray(items) || !items.length) return "";
    return items.map((m) => (m.context_window ? `${m.id}|${m.context_window}` : m.id)).join("\n");
  }

  function updateSshGuide() {
    const rawUrl = ($("local-ai-url")?.value || "http://127.0.0.1:8000/v1").trim();
    let port = "8000";
    try {
      const parsed = new URL(rawUrl);
      port = parsed.port || (parsed.protocol === "https:" ? "443" : "80");
    } catch {}
    const el = $("local-ai-ssh-snippet");
    if (!el) return;
    el.textContent =
      `# 방법 1 (권장): V100 서버에서 odyssey로 역방향 SSH 터널 유지\n` +
      `ssh -NT -o ServerAliveInterval=30 -o ServerAliveCountMax=3 \\\n` +
      `  -R 127.0.0.1:${port}:127.0.0.1:${port} \\\n` +
      `  -R 127.0.0.1:8001:127.0.0.1:8001 odyssey\n\n` +
      `# 방법 2: odyssey에서 V100 서버로 정방향 SSH 터널 유지\n` +
      `ssh -NT -o ServerAliveInterval=30 -o ServerAliveCountMax=3 \\\n` +
      `  -L 127.0.0.1:${port}:127.0.0.1:${port} <user>@<V100_LAN_IP>\n\n` +
      `# 온디맨드 모델 로딩:\n` +
      `# - SSH 방식: odyssey가 V100에서 "/usr/local/bin/v100-load.sh {model}" 실행\n` +
      `# - HTTP 방식: V100에서 scripts/v100_model_agent.py --config models.json 실행 후\n` +
      `#   로드 제어 URL을 http://127.0.0.1:8001/load 로 지정`;
  }

  function applyState(data) {
    loadedState = data;
    $("local-ai-enabled").checked = !!data.enabled;
    $("local-ai-name").value = data.name || "로컬 V100 서버";
    $("local-ai-url").value = data.base_url || "http://127.0.0.1:8000/v1";
    $("local-ai-api-mode").value = data.api_mode || "chat_completions";
    $("local-ai-ctx").value = String(data.context_window || 32768);
    $("local-ai-timeout").value = String(data.timeout_seconds || 300);
    $("local-ai-default-model").value = data.default_model || "";
    $("local-ai-tools").checked = data.enable_tools !== false;
    $("local-ai-light-tools").checked = data.lightweight_tools !== false;
    $("local-ai-reasoning").checked = !!data.send_reasoning_effort;
    $("local-ai-ondemand").checked = !!data.on_demand_load;
    $("local-ai-autoload").checked = data.auto_load_on_select !== false;
    $("local-ai-catalog").value = formatCatalog(data.catalog_models);
    $("local-ai-loader-mode").value = data.loader_mode || "ssh";
    $("local-ai-load-timeout").value = String(data.load_timeout_seconds || 300);
    $("local-ai-ssh-target").value = data.ssh_target || "";
    $("local-ai-ssh-port").value = String(data.ssh_port || 22);
    $("local-ai-ssh-identity").value = data.ssh_identity_file || "";
    $("local-ai-ssh-load-cmd").value = data.ssh_load_command || "";
    $("local-ai-ssh-unload-cmd").value = data.ssh_unload_command || "";
    $("local-ai-control-url").value = data.control_url || "";
    $("local-ai-control-unload-url").value = data.control_unload_url || "";
    $("local-ai-key").value = "";
    $("local-ai-key-hint").textContent = data.has_api_key
      ? "Bearer API 키가 암호화되어 저장됨 (새 키 입력 시 교체)"
      : "저장된 키 없음 (인증 없이 요청)";
    $("local-ai-clear-key").hidden = !data.has_api_key;
    $("local-ai-delete").hidden = !data.configured && !data.has_api_key;
    badgeEl.textContent = data.configured ? "연결됨" : "미연결";
    badgeEl.dataset.ready = String(!!data.configured);
    badgeEl.dataset.connected = String(!!data.configured);
    syncLoaderVisibility();
    updateSshGuide();
    window.GPTLocalLoader?.setConfigHint?.(data);
  }

  function collectPayload(extra = {}) {
    return {
      enabled: $("local-ai-enabled").checked,
      name: $("local-ai-name").value.trim() || "로컬 V100 서버",
      base_url: $("local-ai-url").value.trim(),
      api_mode: $("local-ai-api-mode").value,
      context_window: Number($("local-ai-ctx").value) || 32768,
      timeout_seconds: Number($("local-ai-timeout").value) || 300,
      default_model: $("local-ai-default-model").value.trim(),
      enable_tools: $("local-ai-tools").checked,
      lightweight_tools: $("local-ai-light-tools").checked,
      send_reasoning_effort: $("local-ai-reasoning").checked,
      on_demand_load: $("local-ai-ondemand").checked,
      auto_load_on_select: $("local-ai-autoload").checked,
      catalog_models: $("local-ai-catalog").value,
      loader_mode: $("local-ai-loader-mode").value,
      load_timeout_seconds: Number($("local-ai-load-timeout").value) || 300,
      ssh_target: $("local-ai-ssh-target").value.trim(),
      ssh_port: Number($("local-ai-ssh-port").value) || 22,
      ssh_identity_file: $("local-ai-ssh-identity").value.trim(),
      ssh_load_command: $("local-ai-ssh-load-cmd").value.trim(),
      ssh_unload_command: $("local-ai-ssh-unload-cmd").value.trim(),
      control_url: $("local-ai-control-url").value.trim(),
      control_unload_url: $("local-ai-control-unload-url").value.trim(),
      ...(($("local-ai-key").value || "").trim() ? { api_key: $("local-ai-key").value.trim() } : {}),
      ...extra,
    };
  }

  async function refresh() {
    try {
      const data = await agent.api("/api/providers/local");
      applyState(data);
    } catch (err) {
      statusEl.textContent = err.message || "로컬 AI 설정을 불러오지 못했습니다.";
      statusEl.dataset.error = "true";
    }
  }

  $("local-ai-url").addEventListener("input", updateSshGuide);
  $("local-ai-ondemand").addEventListener("change", syncLoaderVisibility);
  $("local-ai-loader-mode").addEventListener("change", syncLoaderVisibility);

  $("local-ai-test").addEventListener("click", async () => {
    const btn = $("local-ai-test");
    btn.disabled = true;
    statusEl.dataset.error = "false";
    statusEl.textContent = "로컬 AI 서버에 연결 확인 중…";
    try {
      const res = await agent.api("/api/providers/local/test", collectPayload());
      const preview = (res.models || []).slice(0, 5).map((m) => m.id).join(", ");
      statusEl.textContent = `연결 성공 (${res.latency_ms}ms) · 모델 ${res.count}개 감지` + (preview ? `: ${preview}` : "");
      if (res.models?.length && !$("local-ai-default-model").value.trim()) {
        $("local-ai-default-model").value = res.models[0].raw_id || "";
      }
      if (res.models?.[0]?.context_window && Number($("local-ai-ctx").value) === 32768) {
        $("local-ai-ctx").value = String(res.models[0].context_window);
      }
      if (!$("local-ai-enabled").checked) {
        $("local-ai-enabled").checked = true;
      }
    } catch (err) {
      statusEl.textContent = err.message || "연결 테스트에 실패했습니다.";
      statusEl.dataset.error = "true";
    } finally {
      btn.disabled = false;
    }
  });

  form.addEventListener("submit", async (e) => {
    e.preventDefault();
    const saveBtn = $("local-ai-save");
    saveBtn.disabled = true;
    statusEl.dataset.error = "false";
    statusEl.textContent = "저장 중…";
    try {
      const data = await agent.api("/api/providers/local", collectPayload());
      applyState(data);
      statusEl.textContent = data.configured ? "로컬 AI 서버 설정을 저장했습니다." : "저장됨 (비활성 상태)";
      window.dispatchEvent(new CustomEvent("gpt-local-ai-key", { detail: { configured: !!data.configured } }));
    } catch (err) {
      statusEl.textContent = err.message || "저장에 실패했습니다.";
      statusEl.dataset.error = "true";
    } finally {
      saveBtn.disabled = false;
    }
  });

  $("local-ai-clear-key").addEventListener("click", async () => {
    try {
      const data = await agent.api("/api/providers/local", collectPayload({ remove_api_key: true }));
      applyState(data);
      statusEl.dataset.error = "false";
      statusEl.textContent = "저장된 API 키를 삭제했습니다.";
      window.dispatchEvent(new CustomEvent("gpt-local-ai-key", { detail: { configured: !!data.configured } }));
    } catch (err) {
      statusEl.textContent = err.message;
      statusEl.dataset.error = "true";
    }
  });

  $("local-ai-delete").addEventListener("click", async () => {
    if (!await ui.confirm("로컬 AI 서버 연결 해제", "저장된 로컬 AI 서버 설정과 키를 초기화할까요?")) return;
    try {
      const data = await agent.api("/api/providers/local/delete", {});
      applyState(data);
      statusEl.dataset.error = "false";
      statusEl.textContent = "로컬 AI 서버 설정을 초기화했습니다.";
      window.dispatchEvent(new CustomEvent("gpt-local-ai-key", { detail: { configured: false } }));
    } catch (err) {
      statusEl.textContent = err.message;
      statusEl.dataset.error = "true";
    }
  });

  window.addEventListener("gpt-settings-page", (event) => {
    if (event.detail.section === "keys") refresh();
  });
  updateSshGuide();
})();
