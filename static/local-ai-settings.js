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
      `ssh -N -o ServerAliveInterval=30 -o ServerAliveCountMax=3 \\\n` +
      `  -R 127.0.0.1:${port}:127.0.0.1:${port} odyssey\n\n` +
      `# 방법 2: odyssey에서 V100 서버로 정방향 SSH 터널 유지\n` +
      `ssh -N -o ServerAliveInterval=30 -o ServerAliveCountMax=3 \\\n` +
      `  -L 127.0.0.1:${port}:127.0.0.1:${port} <user>@<V100_LAN_IP>\n\n` +
      `# (참고) 같은 스위치 내부망에서 V100 서버가 LAN IP에 직접 바인딩된 경우\n` +
      `# 터널 없이 Base URL을 http://<V100_LAN_IP>:${port}/v1 로 바로 지정해도 됩니다.`;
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
    $("local-ai-key").value = "";
    $("local-ai-key-hint").textContent = data.has_api_key
      ? "Bearer API 키가 암호화되어 저장됨 (새 키 입력 시 교체)"
      : "저장된 키 없음 (인증 없이 요청)";
    $("local-ai-clear-key").hidden = !data.has_api_key;
    $("local-ai-delete").hidden = !data.configured && !data.has_api_key;
    badgeEl.textContent = data.configured ? "연결됨" : "미연결";
    badgeEl.dataset.ready = String(!!data.configured);
    updateSshGuide();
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
