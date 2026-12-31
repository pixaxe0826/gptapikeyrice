/* Persistent Goal Loop UI — Codex / GPT-6.3 Astra style interaction:
 * - Clean parameter-only Settings modal (prompt itself is the goal)
 * - Sticky Progress Row + Steer/Queue Chip Tray docked directly above #composer
 * - Safe Steer on Enter (with 1-click "즉시 반영" interrupt, Edit, Cancel on the pending chip)
 * - Post-Run Follow-up Queue on Tab (auto-submits after completion, or promote to live Steer)
 * - Natural, clean chat stream with compact collapsible evaluation milestones and zero noise
 */
"use strict";
(() => {
  const $ = id => document.getElementById(id);
  const terminal = new Set(["completed", "failed", "cancelled", "recovery_required", "budget_exhausted"]);
  const phaseLabel = {
    initializing: "준비 중",
    executing: "실행 중",
    evaluating: "자체 점검 중",
    pivoting: "방향 전환 중",
    waiting_children: "서브에이전트 대기",
    paused: "일시 정지",
    achieved: "목표 달성",
    stopped: "중단됨",
    budget_exhausted: "한도 도달",
    blocked: "확인 필요",
    failed: "오류 종료",
  };
  const verdictLabel = {
    achieved: "목표 달성",
    continue: "계속 진행",
    pivot: "방향 전환(Pivot)",
    blocked: "확인 필요",
  };
  const DEFAULTS = {
    enabled: false,
    goal: "",
    direction: "",
    max_iterations: 8,
    max_steps_per_iteration: 25,
    max_minutes: 120,
    max_cost_usd: null,
    allow_subagents: true,
    allow_write_subagents: false,
    evaluator_mode: "fresh",
    evaluator_model: "",
    evaluator_effort: "default",
    reset_context_between_iterations: true,
    pivot_after_stalls: 2,
    require_project_check: true,
  };

  let settings = { ...DEFAULTS };
  let activeEnabled = false;
  let loaded = false;
  const mounted = new Map();        // runId -> entry
  const activeByChat = new Map();   // chatId -> run (non-terminal persistent runs)
  const liveMeta = new Map();       // runId -> { activity, elapsedSeconds }
  const followUpQueue = new Map();  // chatId -> [{ id, text }]
  let currentDockChatId = null;
  let inspectRunId = null;
  let inspectTimer = null;

  function fmtDuration(seconds) {
    seconds = Math.max(0, Math.floor(seconds || 0));
    const h = Math.floor(seconds / 3600);
    const m = Math.floor((seconds % 3600) / 60);
    const s = seconds % 60;
    if (h > 0) return `${h}시간 ${m}분`;
    if (m > 0) return `${m}분 ${s}초`;
    return `${s}초`;
  }

  function fmtMinutesShort(minutes) {
    minutes = Number(minutes) || 120;
    if (minutes >= 60 && minutes % 60 === 0) return `${minutes / 60}시간`;
    return `${minutes}분`;
  }

  function notifySync() {
    window.dispatchEvent(new CustomEvent("gpt-persistent-ui-sync"));
  }

  function renderMarkdown(target, text, highlight = true, context = null) {
    if (window.GPTMarkdown) {
      window.GPTMarkdown(target, text || "", highlight, context);
    } else {
      target.textContent = text || "";
    }
  }

  function nearBottom() {
    const area = $("scroll-area");
    if (!area) return false;
    return area.scrollHeight - area.scrollTop - area.clientHeight < 150;
  }

  function scrollBottomIfFollowing(wasNear) {
    if (!wasNear) return;
    const area = $("scroll-area");
    if (area) area.scrollTop = area.scrollHeight;
  }

  function restoreToPrompt(text) {
    const prompt = $("prompt");
    if (!prompt) return;
    prompt.value = text;
    prompt.dispatchEvent(new Event("input", { bubbles: true }));
    prompt.focus();
    prompt.setSelectionRange(prompt.value.length, prompt.value.length);
  }

  /* 1. Composer Toggle Pill + Sidebar Shortcut + Sticky Dock directly above #composer */
  const tools = document.querySelector(".composer-tools");
  const composerForm = $("composer");
  const sidebarSettingsBtn = $("settings");

  const composerGroup = document.createElement("div");
  composerGroup.id = "persistent-composer-group";
  composerGroup.className = "persistent-composer-group";
  composerGroup.innerHTML = `
    <label class="worker-chat-toggle persistent-chat-toggle" title="켜 두면 평소처럼 대화창에 프롬프트를 입력해도 목표 달성까지 자동 반복·자체 평가·방향 전환을 수행합니다.">
      <input id="use-persistent" type="checkbox" role="switch">
      <span>∞ Persistent</span>
    </label>
    <button id="open-persistent-settings" class="persistent-gear-btn" type="button" title="Persistent 반복·시간·평가 설정 열기" aria-label="Persistent 설정">설정</button>
  `;
  if (tools) tools.append(composerGroup);

  const dock = document.createElement("div");
  dock.id = "persistent-dock";
  dock.className = "persistent-dock";
  dock.hidden = true;
  dock.innerHTML = `
    <div id="persistent-dock-queue" class="persistent-dock-queue" hidden></div>
    <div id="persistent-dock-bar" class="persistent-dock-bar" hidden>
      <div class="persistent-dock-main">
        <span id="persistent-dock-dot" class="persistent-pulse-dot" aria-hidden="true"></span>
        <strong id="persistent-dock-phase">∞ 실행 중</strong>
        <span id="persistent-dock-metrics" class="persistent-dock-metrics"></span>
        <span id="persistent-dock-activity" class="persistent-dock-activity"></span>
        <div class="persistent-dock-actions">
          <button id="persistent-dock-pause" type="button">일시 정지</button>
          <button id="persistent-dock-inspect" type="button">상세</button>
        </div>
      </div>
      <div class="persistent-progress-track"><div id="persistent-dock-fill" class="persistent-progress-fill"></div></div>
    </div>
  `;
  if (composerForm) composerForm.before(dock);

  const sidebarBtn = document.createElement("button");
  sidebarBtn.id = "sidebar-persistent";
  sidebarBtn.className = "sidebar-action";
  sidebarBtn.type = "button";
  sidebarBtn.innerHTML = '<span aria-hidden="true">∞</span> Persistent 설정 <small id="persistent-sidebar-badge" class="persistent-mini-badge" hidden>ON</small>';
  if (sidebarSettingsBtn) sidebarSettingsBtn.before(sidebarBtn);

  /* 2. Parameter-Only Persistent Settings Dialog */
  const settingsDialog = document.createElement("dialog");
  settingsDialog.id = "persistent-dialog";
  settingsDialog.className = "persistent-dialog";
  settingsDialog.setAttribute("aria-labelledby", "persistent-dialog-title");
  settingsDialog.innerHTML = `
    <form id="persistent-settings-form" class="persistent-dialog-shell" autocomplete="off">
      <header class="persistent-dialog-header">
        <div>
          <h2 id="persistent-dialog-title">∞ Persistent 실행 설정</h2>
          <p class="persistent-dialog-subtitle">반복 횟수·실행 시간·평가 방식을 지정합니다. 실제 목표와 지시사항은 평소처럼 대화 입력창에 자유롭게 작성하세요.</p>
        </div>
        <button id="close-persistent-dialog" class="icon-button" type="button" aria-label="Persistent 설정 닫기">×</button>
      </header>
      <div class="persistent-dialog-body">
        <section class="persistent-section-card">
          <label class="persistent-switch-row">
            <span>Persistent 모드 활성화<small>대화창에 프롬프트를 보내면 목표 달성까지 반복·자체 평가·방향 전환을 수행하며 중간 보고를 출력합니다.</small></span>
            <input id="p-enabled" type="checkbox" role="switch">
          </label>
        </section>

        <section class="persistent-section-card">
          <h3>반복 및 실행 시간</h3>
          <div class="persistent-grid-3">
            <label class="persistent-field">
              <span>최대 반복 횟수</span>
              <input id="p-max-iter" type="number" min="1" max="50" required>
              <small>1~50회</small>
            </label>
            <label class="persistent-field">
              <span>반복당 최대 도구 스텝</span>
              <input id="p-max-steps" type="number" min="3" max="60" required>
              <small>3~60스텝 후 평가</small>
            </label>
            <label class="persistent-field">
              <span>최대 실행 시간 (분)</span>
              <input id="p-max-min" type="number" min="5" max="1440" required>
              <small>최대 1440분(24시간)</small>
            </label>
          </div>
          <div class="persistent-time-presets" role="group" aria-label="실행 시간 빠른 선택">
            <button type="button" data-minutes="15">15분</button>
            <button type="button" data-minutes="30">30분</button>
            <button type="button" data-minutes="120">2시간</button>
            <button type="button" data-minutes="360">6시간</button>
            <button type="button" data-minutes="720">12시간</button>
            <button type="button" data-minutes="1440">24시간</button>
          </div>
          <label class="persistent-field" style="margin-top:10px;">
            <span>최대 추정 비용 한도 (USD · 선택)</span>
            <input id="p-max-cost" type="number" min="0.01" max="10000" step="0.01" placeholder="비우면 무제한 (예: 20 또는 50)">
            <small>누적 추정 비용이 한도에 도달하면 파일과 평가 기록을 보존하고 안전하게 일시 정지합니다.</small>
          </label>
        </section>

        <section class="persistent-section-card">
          <h3>자체 평가 · 방향 전환(Pivot) · 문맥 관리</h3>
          <div class="persistent-grid-2">
            <label class="persistent-field">
              <span>평가 방식</span>
              <select id="p-eval-mode">
                <option value="fresh">독립 컨텍스트 평가 (권장)</option>
                <option value="same">동일 문맥 내 자체 평가</option>
              </select>
              <small>독립 평가는 자기 작업에 대한 과대평가를 줄입니다.</small>
            </label>
            <label class="persistent-field">
              <span>연속 정체 시 자동 피벗</span>
              <input id="p-stalls" type="number" min="1" max="10" required>
              <small>진척 없는 반복이 N회 연속이면 전략 전환</small>
            </label>
          </div>
          <div class="persistent-grid-2">
            <label class="persistent-field">
              <span>평가 모델 (선택)</span>
              <input id="p-eval-model" list="persistent-model-datalist" maxlength="128" placeholder="비우면 현재 대화 모델 사용">
              <datalist id="persistent-model-datalist"></datalist>
            </label>
            <label class="persistent-field">
              <span>평가 추론 수준</span>
              <select id="p-eval-effort">
                <option value="default">대화 모델과 동일</option>
                <option value="low">low</option>
                <option value="medium">medium</option>
                <option value="high">high</option>
                <option value="xhigh">xhigh</option>
                <option value="max">max</option>
              </select>
            </label>
          </div>
          <label class="persistent-switch-row">
            <span>반복 간 컨텍스트 초기화 + 구조화 핸드오프<small>매 반복마다 핵심 목표·평가·변경 요약만 전달해 장시간 문맥 오염을 방지합니다.</small></span>
            <input id="p-reset-ctx" type="checkbox" role="switch">
          </label>
          <label class="persistent-switch-row">
            <span>프로젝트 완료 검사(check_command) 통과 필수<small>검사 명령이 설정된 프로젝트에서는 검사 통과 전까지 목표 달성을 승인하지 않습니다.</small></span>
            <input id="p-require-check" type="checkbox" role="switch">
          </label>
        </section>

        <section class="persistent-section-card">
          <h3>서브에이전트 연동</h3>
          <label class="persistent-switch-row">
            <span>Persistent 실행 중 서브에이전트 기동 허용<small>독립 탐색·병렬 분석·코드 리뷰가 필요할 때 자동으로 하위 에이전트를 활용합니다.</small></span>
            <input id="p-subagents" type="checkbox" role="switch">
          </label>
          <label class="persistent-switch-row">
            <span>서브에이전트 파일 쓰기(worktree) 허용<small>로컬 Git 프로젝트에서 하위 에이전트가 격리된 브랜치에 직접 수정·커밋할 수 있습니다.</small></span>
            <input id="p-write-subagents" type="checkbox" role="switch">
          </label>
        </section>
      </div>
      <footer class="persistent-dialog-footer">
        <span id="p-settings-status" class="persistent-steer-status" role="status"></span>
        <div class="persistent-dialog-footer-actions">
          <button id="p-reset-defaults" class="persistent-btn-secondary" type="button">기본값</button>
          <button id="p-save-settings" class="persistent-btn-primary" type="submit">저장</button>
        </div>
      </footer>
    </form>
  `;
  document.body.append(settingsDialog);

  /* 3. Status Inspector Modal */
  const statusDialog = document.createElement("dialog");
  statusDialog.id = "persistent-status-dialog";
  statusDialog.className = "persistent-dialog";
  statusDialog.setAttribute("aria-labelledby", "persistent-status-title");
  statusDialog.innerHTML = `
    <div class="persistent-dialog-shell">
      <header class="persistent-dialog-header">
        <div>
          <h2 id="persistent-status-title">∞ Persistent 진행 상태 상세</h2>
          <p id="persistent-status-meta" class="persistent-dialog-subtitle">불러오는 중…</p>
        </div>
        <button id="close-persistent-status" class="icon-button" type="button" aria-label="상태 창 닫기">×</button>
      </header>
      <div id="persistent-status-body" class="persistent-dialog-body"></div>
      <footer class="persistent-dialog-footer">
        <span id="persistent-status-notice" class="persistent-steer-status" role="status"></span>
        <div class="persistent-dialog-footer-actions">
          <button id="persistent-status-refresh" class="persistent-btn-secondary" type="button">새로고침</button>
          <button id="persistent-status-close-btn" class="persistent-btn-primary" type="button">닫기</button>
        </div>
      </footer>
    </div>
  `;
  document.body.append(statusDialog);

  function syncComposerUI() {
    const toggle = $("use-persistent");
    if (toggle) toggle.checked = activeEnabled;
    composerGroup.classList.toggle("is-active", activeEnabled);
    const gearBtn = $("open-persistent-settings");
    if (gearBtn) {
      gearBtn.textContent = activeEnabled
        ? `${settings.max_iterations}회·${fmtMinutesShort(settings.max_minutes)}`
        : "설정";
    }
    const badge = $("persistent-sidebar-badge");
    if (badge) badge.hidden = !activeEnabled;
  }

  function fillSettingsForm(val) {
    $("p-enabled").checked = !!val.enabled;
    $("p-max-iter").value = val.max_iterations;
    $("p-max-steps").value = val.max_steps_per_iteration;
    $("p-max-min").value = val.max_minutes;
    if ($("p-max-cost")) $("p-max-cost").value = val.max_cost_usd ?? "";
    $("p-eval-mode").value = val.evaluator_mode || "fresh";
    $("p-stalls").value = val.pivot_after_stalls;
    $("p-eval-model").value = val.evaluator_model || "";
    $("p-eval-effort").value = val.evaluator_effort || "default";
    $("p-reset-ctx").checked = val.reset_context_between_iterations !== false;
    $("p-require-check").checked = val.require_project_check !== false;
    $("p-subagents").checked = val.allow_subagents !== false;
    $("p-write-subagents").checked = !!val.allow_write_subagents;
    highlightTimePreset(val.max_minutes);
  }

  function highlightTimePreset(minutes) {
    settingsDialog.querySelectorAll(".persistent-time-presets button").forEach(btn => {
      btn.classList.toggle("active", Number(btn.dataset.minutes) === Number(minutes));
    });
  }

  function readSettingsForm() {
    return {
      enabled: $("p-enabled").checked,
      goal: "",
      direction: "",
      max_iterations: Number($("p-max-iter").value),
      max_steps_per_iteration: Number($("p-max-steps").value),
      max_minutes: Number($("p-max-min").value),
      max_cost_usd: $("p-max-cost")?.value?.trim() ? Number($("p-max-cost").value) : null,
      evaluator_mode: $("p-eval-mode").value,
      pivot_after_stalls: Number($("p-stalls").value),
      evaluator_model: $("p-eval-model").value.trim(),
      evaluator_effort: $("p-eval-effort").value,
      reset_context_between_iterations: $("p-reset-ctx").checked,
      require_project_check: $("p-require-check").checked,
      allow_subagents: $("p-subagents").checked,
      allow_write_subagents: $("p-write-subagents").checked,
    };
  }

  async function loadSettings() {
    if (!window.GPTAgent) return;
    try {
      const data = await window.GPTAgent.api("/api/persistent/settings");
      if (data?.settings) {
        settings = { ...DEFAULTS, ...data.settings };
        activeEnabled = !!settings.enabled;
        loaded = true;
        fillSettingsForm(settings);
        syncComposerUI();
      }
    } catch { /* Server may not be ready yet. */ }
  }

  async function openSettings() {
    if (!loaded) await loadSettings();
    fillSettingsForm({ ...settings, enabled: activeEnabled });
    $("p-settings-status").textContent = "";
    $("p-settings-status").classList.remove("is-error");
    settingsDialog.showModal();
    try {
      const data = await window.GPTAgent.api("/api/models");
      const filter = window.GPTModelFilter;
      const ids = (data.models || []).map(m => m.id).filter(id => !filter || filter.isDisplayedModel(id));
      const sorted = filter ? filter.sortModelsNewest(ids) : ids;
      $("persistent-model-datalist").replaceChildren(...sorted.map(id => new Option(id, id)));
    } catch { /* Optional autocomplete. */ }
  }

  $("use-persistent")?.addEventListener("change", async event => {
    activeEnabled = event.target.checked;
    syncComposerUI();
    try {
      const data = await window.GPTAgent.api("/api/persistent/settings", { enabled: activeEnabled });
      if (data?.settings) settings = { ...DEFAULTS, ...data.settings };
    } catch { /* Keep local toggle state if offline. */ }
  });
  $("open-persistent-settings")?.addEventListener("click", openSettings);
  sidebarBtn.addEventListener("click", openSettings);
  $("close-persistent-dialog").addEventListener("click", () => settingsDialog.close());
  $("p-max-min").addEventListener("input", () => highlightTimePreset(Number($("p-max-min").value)));
  settingsDialog.querySelectorAll(".persistent-time-presets button").forEach(btn => {
    btn.addEventListener("click", () => {
      $("p-max-min").value = btn.dataset.minutes;
      highlightTimePreset(Number(btn.dataset.minutes));
    });
  });
  $("p-reset-defaults").addEventListener("click", () => {
    fillSettingsForm({ ...DEFAULTS, enabled: $("p-enabled").checked });
    $("p-settings-status").textContent = "기본값을 불러왔습니다. 저장을 누르면 적용됩니다.";
    $("p-settings-status").classList.remove("is-error");
  });
  $("persistent-settings-form").addEventListener("submit", async event => {
    event.preventDefault();
    const status = $("p-settings-status");
    const submitBtn = $("p-save-settings");
    status.textContent = "저장 중…";
    status.classList.remove("is-error");
    submitBtn.disabled = true;
    try {
      const payload = readSettingsForm();
      const data = await window.GPTAgent.api("/api/persistent/settings", payload);
      settings = { ...DEFAULTS, ...data.settings };
      activeEnabled = !!settings.enabled;
      syncComposerUI();
      status.textContent = "저장됨";
      setTimeout(() => { if (settingsDialog.open) settingsDialog.close(); }, 250);
    } catch (err) {
      status.textContent = err.message || "저장에 실패했습니다.";
      status.classList.add("is-error");
    } finally {
      submitBtn.disabled = false;
    }
  });

  /* 4. Sticky Progress Dock & Steer/Queue Chip Tray directly above #composer */
  async function togglePauseForRun(run) {
    if (!run?.persistent) return;
    const btn = $("persistent-dock-pause");
    if (btn) btn.disabled = true;
    try {
      const endpoint = run.persistent.paused ? "resume" : "pause";
      const data = await window.GPTAgent.api(
        `/api/runs/${encodeURIComponent(run.id)}/persistent/${endpoint}`,
        endpoint === "pause" ? { interrupt_now: true } : {},
      );
      if (data?.persistent) {
        run.persistent = data.persistent;
        const entry = mounted.get(run.id);
        if (entry) { entry.run.persistent = data.persistent; updateEntry(entry); }
        renderDock();
      }
    } catch (err) {
      alert(err.message || "요청에 실패했습니다.");
    } finally {
      if (btn) btn.disabled = false;
    }
  }

  function fmtUsd(value) {
    const n = Number(value);
    if (!Number.isFinite(n) || n <= 0) return "";
    return n < 0.01 ? `~$${n.toFixed(4)}` : `~$${n.toFixed(2)}`;
  }

  async function escalateSteer(run, steerId) {
    try {
      const url = run.persistent
        ? `/api/runs/${encodeURIComponent(run.id)}/persistent/steer/interrupt`
        : `/api/runs/${encodeURIComponent(run.id)}/steer/interrupt`;
      const data = await window.GPTAgent.api(url, { steer_id: steerId });
      if (data?.persistent) {
        run.persistent = data.persistent;
        const entry = mounted.get(run.id);
        if (entry) {
          entry.run.persistent = data.persistent;
          entry.liveDraftText = "";
          renderLiveDraft(entry, true);
          updateEntry(entry);
        }
      } else if (Array.isArray(data?.pending)) {
        run.liveSteers = data.pending;
      }
      renderDock();
    } catch (err) {
      alert(err.message || "즉시 반영 요청에 실패했습니다.");
    }
  }

  async function cancelSteer(run, steerId, editBack = false) {
    const existing = run.persistent
      ? (run.persistent.steerings || []).find(s => s.id === steerId)
      : (run.liveSteers || []).find(s => s.id === steerId);
    try {
      const url = run.persistent
        ? `/api/runs/${encodeURIComponent(run.id)}/persistent/steer/cancel`
        : `/api/runs/${encodeURIComponent(run.id)}/steer/cancel`;
      const data = await window.GPTAgent.api(url, { steer_id: steerId });
      if (data?.persistent) {
        run.persistent = data.persistent;
        const entry = mounted.get(run.id);
        if (entry) { entry.run.persistent = data.persistent; updateEntry(entry); }
      } else if (Array.isArray(data?.pending)) {
        run.liveSteers = data.pending;
      }
      renderDock();
      if (editBack && existing?.message) restoreToPrompt(existing.message);
    } catch (err) {
      alert(err.message || "취소하지 못했습니다.");
    }
  }

  function renderDock() {
    const chatId = currentDockChatId;
    const run = chatId ? activeByChat.get(chatId) : null;
    const activeRun = run && !terminal.has(run.status) ? run : null;
    const isPersistent = !!(activeRun && activeRun.persistent);
    const queuedItems = chatId ? (followUpQueue.get(chatId) || []) : [];
    const pendingSteers = activeRun
      ? (isPersistent
        ? (activeRun.persistent.steerings || []).filter(s => s.status === "pending")
        : (activeRun.liveSteers || []).filter(s => s.status === "pending"))
      : [];

    const queueBox = $("persistent-dock-queue");
    const barBox = $("persistent-dock-bar");

    if (pendingSteers.length || queuedItems.length) {
      queueBox.replaceChildren();
      for (const s of pendingSteers) {
        const chip = document.createElement("div");
        chip.className = "persistent-dock-chip is-steer";
        const kind = document.createElement("span");
        kind.className = "persistent-chip-kind";
        kind.textContent = s.interrupt_now ? "즉시 반영 중" : "다음 스텝 반영";
        const text = document.createElement("span");
        text.className = "persistent-chip-text";
        text.textContent = s.message;
        text.title = s.message;
        const actions = document.createElement("div");
        actions.className = "persistent-chip-actions";
        if (!s.interrupt_now) {
          const btnNow = document.createElement("button");
          btnNow.type = "button";
          btnNow.className = "is-accent";
          btnNow.textContent = "즉시 반영";
          btnNow.title = "현재 생성을 중단하고 지금 바로 반영";
          btnNow.onclick = () => escalateSteer(activeRun, s.id);
          actions.append(btnNow);
        }
        const btnEdit = document.createElement("button");
        btnEdit.type = "button";
        btnEdit.textContent = "편집";
        btnEdit.onclick = () => cancelSteer(activeRun, s.id, true);
        const btnCancel = document.createElement("button");
        btnCancel.type = "button";
        btnCancel.textContent = "취소";
        btnCancel.onclick = () => cancelSteer(activeRun, s.id, false);
        actions.append(btnEdit, btnCancel);
        chip.append(kind, text, actions);
        queueBox.append(chip);
      }

      for (const item of queuedItems) {
        const chip = document.createElement("div");
        chip.className = "persistent-dock-chip is-queue";
        const kind = document.createElement("span");
        kind.className = "persistent-chip-kind";
        kind.textContent = "완료 후 전송";
        const text = document.createElement("span");
        text.className = "persistent-chip-text";
        text.textContent = item.text;
        text.title = item.text;
        const actions = document.createElement("div");
        actions.className = "persistent-chip-actions";
        if (activeRun) {
          const btnPromote = document.createElement("button");
          btnPromote.type = "button";
          btnPromote.className = "is-accent";
          btnPromote.textContent = "지금 반영";
          btnPromote.onclick = async () => {
            removeFollowUp(chatId, item.id);
            await sendLiveMessage(chatId, item.text, { interruptNow: false });
          };
          actions.append(btnPromote);
        }
        const btnEdit = document.createElement("button");
        btnEdit.type = "button";
        btnEdit.textContent = "편집";
        btnEdit.onclick = () => {
          removeFollowUp(chatId, item.id);
          restoreToPrompt(item.text);
        };
        const btnDel = document.createElement("button");
        btnDel.type = "button";
        btnDel.textContent = "삭제";
        btnDel.onclick = () => removeFollowUp(chatId, item.id);
        actions.append(btnEdit, btnDel);
        chip.append(kind, text, actions);
        queueBox.append(chip);
      }
      queueBox.hidden = false;
    } else {
      queueBox.hidden = true;
      queueBox.replaceChildren();
    }

    if (activeRun && isPersistent) {
      const p = activeRun.persistent;
      const meta = liveMeta.get(activeRun.id) || {};
      const paused = !!p.paused;
      const dot = $("persistent-dock-dot");
      dot.classList.toggle("is-paused", paused);
      $("persistent-dock-phase").textContent = paused
        ? "⏸ 일시 정지 (토큰 미사용)"
        : `∞ ${phaseLabel[p.phase] || p.phase}`;
      const elapsed = meta.elapsedSeconds ?? p.elapsed_seconds ?? 0;
      const metricParts = [
        `반복 ${p.iteration}/${p.max_iterations}`,
        `${p.progress_percent || 0}%`,
      ];
      if (p.pivot_count > 0) metricParts.push(`피벗 ${p.pivot_count}회`);
      if (elapsed > 0) metricParts.push(fmtDuration(elapsed));
      const costText = fmtUsd(activeRun.usage?.estimated_usd);
      if (costText) metricParts.push(costText);
      $("persistent-dock-metrics").textContent = metricParts.join(" · ");

      const actEl = $("persistent-dock-activity");
      const actText = paused
        ? "입력창에 지시를 보내면 바로 재개됩니다"
        : (meta.activity && meta.activity !== "작업 중" ? meta.activity : "");
      actEl.textContent = actText;
      actEl.hidden = !actText;

      const pauseBtn = $("persistent-dock-pause");
      pauseBtn.hidden = false;
      pauseBtn.textContent = paused ? "재개" : "일시 정지";
      pauseBtn.onclick = () => togglePauseForRun(activeRun);
      const inspectBtn = $("persistent-dock-inspect");
      inspectBtn.hidden = false;
      inspectBtn.onclick = () => openStatusInspector(activeRun.id);
      $("persistent-dock-fill").style.width = `${Math.max(0, Math.min(100, p.progress_percent || 0))}%`;
      barBox.querySelector(".persistent-progress-track").hidden = false;
      barBox.hidden = false;
    } else {
      barBox.hidden = true;
    }

    dock.hidden = queueBox.hidden && barBox.hidden;
  }

  function enqueueFollowUp(chatId, text) {
    if (!chatId || !text) return;
    const list = followUpQueue.get(chatId) || [];
    list.push({ id: crypto.randomUUID(), text });
    followUpQueue.set(chatId, list);
    renderDock();
  }

  function removeFollowUp(chatId, id) {
    const list = followUpQueue.get(chatId);
    if (!list) return;
    const next = list.filter(item => item.id !== id);
    if (next.length) followUpQueue.set(chatId, next);
    else followUpQueue.delete(chatId);
    renderDock();
  }

  function shiftFollowUp(chatId) {
    const list = followUpQueue.get(chatId);
    if (!list || !list.length) return null;
    const first = list.shift();
    if (!list.length) followUpQueue.delete(chatId);
    renderDock();
    return first?.text || null;
  }

  /* 5. Conversational Stream Rendering inside Main Chat Area */
  function buildFallbackFeed(p) {
    const items = [];
    for (const s of p.steerings || []) {
      items.push({
        id: `steer-${s.id || s.created_at}`,
        kind: "user",
        iteration: s.applied_at_iteration || 1,
        text: s.message || "",
        meta: { steer_id: s.id, status: s.status, applied_at_iteration: s.applied_at_iteration },
        created_at: s.created_at || "",
      });
    }
    for (const ev of p.evaluations || []) {
      items.push({
        id: `eval-${ev.iteration}-${ev.created_at}`,
        kind: ev.verdict === "pivot" ? "pivot" : "eval",
        iteration: ev.iteration,
        text: ev.summary || "",
        meta: {
          verdict: ev.verdict,
          progress_percent: ev.progress_percent,
          goal_alignment: ev.goal_alignment,
          gaps: ev.gaps || [],
          pivot_reason: ev.pivot_reason || "",
          next_direction: ev.next_direction || "",
        },
        created_at: ev.created_at || "",
      });
    }
    items.sort((a, b) => String(a.created_at || "").localeCompare(String(b.created_at || "")));
    return items;
  }

  function renderMilestone(ev, maxIter, expandedByDefault = false) {
    const meta = ev.meta || ev;
    const verdict = meta.verdict || "continue";
    const pct = meta.progress_percent ?? 0;
    const details = document.createElement("details");
    details.className = "persistent-milestone";
    details.dataset.verdict = verdict;
    if (expandedByDefault || verdict === "pivot" || verdict === "blocked") {
      details.open = true;
    }

    const summary = document.createElement("summary");
    const icon = verdict === "achieved" ? "✓" : verdict === "pivot" ? "↻" : verdict === "blocked" ? "!" : "·";
    const badge = document.createElement("span");
    badge.className = "persistent-milestone-badge";
    const iterText = maxIter ? `반복 ${ev.iteration}/${maxIter}` : `반복 ${ev.iteration}`;
    badge.textContent = `${icon} ${iterText} · ${verdictLabel[verdict] || verdict} (${pct}%)`;
    const excerpt = document.createElement("span");
    excerpt.className = "persistent-milestone-excerpt";
    excerpt.textContent = ev.text || ev.summary || "";
    summary.append(badge, excerpt);
    details.append(summary);

    const body = document.createElement("div");
    body.className = "persistent-milestone-body";
    const full = document.createElement("p");
    full.textContent = ev.text || ev.summary || "";
    body.append(full);

    if (meta.pivot_reason) {
      const pivot = document.createElement("p");
      pivot.className = "persistent-milestone-pivot";
      pivot.textContent = `피벗 사유: ${meta.pivot_reason}`;
      body.append(pivot);
    }
    if (meta.gaps && meta.gaps.length) {
      const gaps = document.createElement("p");
      gaps.className = "persistent-milestone-detail";
      gaps.textContent = `남은 과제: ${meta.gaps.join(" / ")}`;
      body.append(gaps);
    }
    if (meta.next_direction && verdict !== "achieved") {
      const next = document.createElement("p");
      next.className = "persistent-milestone-next";
      next.textContent = `다음 방향: ${meta.next_direction}`;
      body.append(next);
    }
    details.append(body);
    return details;
  }

  function renderFeedItem(item, run, maxIter, prevIteration) {
    const frag = document.createDocumentFragment();
    if (item.kind === "assistant" && prevIteration && item.iteration > prevIteration) {
      const sep = document.createElement("div");
      sep.className = "persistent-iter-divider";
      sep.innerHTML = `<span>반복 ${item.iteration}/${maxIter}</span>`;
      frag.append(sep);
    }

    if (item.kind === "user") {
      const wrap = document.createElement("div");
      wrap.className = "persistent-msg-user-wrap";
      const bubble = document.createElement("div");
      bubble.className = "persistent-msg-user";
      if (window.GPTLinkify) window.GPTLinkify(bubble, item.text || "");
      else bubble.textContent = item.text || "";
      wrap.append(bubble);
      frag.append(wrap);
      return frag;
    }

    if (item.kind === "eval" || item.kind === "pivot") {
      frag.append(renderMilestone(item, maxIter, false));
      return frag;
    }

    const block = document.createElement("div");
    block.className = "persistent-msg-assistant";
    const body = document.createElement("div");
    body.className = "markdown";
    renderMarkdown(body, item.text || "", true, { chatId: run.chat_id, messageId: run.answer_id });
    block.append(body);
    frag.append(block);
    return frag;
  }

  function syncActiveRegistry(run) {
    const isActive = !!(run && !terminal.has(run.status));
    if (isActive) {
      const prev = activeByChat.get(run.chat_id);
      if (prev && prev.id === run.id) {
        Object.assign(prev, run);
      } else {
        activeByChat.set(run.chat_id, { ...run, liveSteers: run.liveSteers || [] });
      }
    } else if (run && activeByChat.get(run.chat_id)?.id === run.id) {
      activeByChat.delete(run.chat_id);
    }
    renderDock();
    notifySync();
  }

  function updateEntry(entry) {
    const { run } = entry;
    const p = run.persistent;
    if (!p) return;
    const done = terminal.has(run.status);
    syncActiveRegistry(run);

    if (entry.article) {
      entry.article.classList.toggle("is-persistent-active", !done);
    }

    // Completed summary pill inside .agent-work-progress (while running, Sticky Dock owns live status!)
    entry.doneSummary.hidden = !done;
    if (done) {
      entry.doneBadge.textContent = `∞ ${phaseLabel[p.phase] || p.phase}`;
      entry.doneBadge.dataset.phase = p.phase;
      const parts = [`반복 ${p.iteration}/${p.max_iterations}`, `${p.progress_percent || 0}%`];
      if (p.pivot_count > 0) parts.push(`피벗 ${p.pivot_count}회`);
      entry.doneMeta.textContent = parts.join(" · ");
    }

    // Conversational feed: pending user steers stay in the Dock Tray above #composer until applied!
    const rawFeed = Array.isArray(p.feed) && p.feed.length ? p.feed : buildFallbackFeed(p);
    let visibleFeed = rawFeed.filter(it => {
      if (it.kind === "user" && !done && it.meta?.status === "pending") return false;
      return true;
    });

    const finalContent = (run.content || entry.article?.querySelector(".message-content")?.textContent || "").trim();
    if (done && finalContent && visibleFeed.length) {
      const lastAssistantIdx = [...visibleFeed].map((it, idx) => ({ it, idx }))
        .reverse()
        .find(({ it }) => it.kind === "assistant" && it.meta?.stage === "iteration_report")?.idx;
      if (lastAssistantIdx !== undefined) {
        const candidate = (visibleFeed[lastAssistantIdx].text || "").trim();
        const prefix = candidate.slice(0, 80);
        if (prefix && finalContent.includes(prefix)) {
          visibleFeed = visibleFeed.filter((_, idx) => idx !== lastAssistantIdx);
        }
      }
    }

    const feedSig = `${done ? 1 : 0}|` + visibleFeed.map(it =>
      `${it.id}:${it.kind}:${it.meta?.status || ""}:${(it.text || "").length}`
    ).join(",");

    const wasNear = nearBottom();
    if (entry.feedSig !== feedSig) {
      entry.feedSig = feedSig;
      entry.feedList.replaceChildren();
      let prevIter = 1;
      for (const it of visibleFeed) {
        entry.feedList.append(renderFeedItem(it, run, p.max_iterations, prevIter));
        if (it.iteration) prevIter = it.iteration;
      }
    }

    if (done) {
      entry.liveDraftText = "";
      entry.liveDraft.hidden = true;
      entry.liveDraft.replaceChildren();
    }

    const hasStreamContent = visibleFeed.length > 0 || !!entry.liveDraftText;
    entry.stream.hidden = !hasStreamContent;

    const msgContent = entry.article?.querySelector(".message-content");
    if (msgContent) {
      msgContent.hidden = !done && hasStreamContent;
    }

    if (hasStreamContent) scrollBottomIfFollowing(wasNear);
  }

  function renderLiveDraft(entry, force = false) {
    const nowMs = performance.now();
    if (!force && nowMs - entry.lastDraftRender < 80) return;
    entry.lastDraftRender = nowMs;
    const text = entry.liveDraftText;
    if (!text) {
      entry.liveDraft.hidden = true;
      entry.liveDraft.replaceChildren();
      return;
    }
    const wasNear = nearBottom();
    entry.liveDraft.hidden = false;
    renderMarkdown(entry.liveDraft, text, false, { chatId: entry.run.chat_id, messageId: entry.run.answer_id });
    entry.stream.hidden = false;
    const msgContent = entry.article?.querySelector(".message-content");
    if (msgContent && !terminal.has(entry.run.status)) msgContent.hidden = true;
    scrollBottomIfFollowing(wasNear);
  }

  function mount(card, run, meta = null) {
    if (!run?.persistent) return;
    if (meta) {
      liveMeta.set(run.id, meta);
      if (run.chat_id === currentDockChatId) renderDock();
    }
    const article = card.closest(".message.assistant");
    let entry = mounted.get(run.id);
    if (!entry) {
      // Compact finished-state badge inside .agent-work-progress (hidden while running)
      const doneSummary = document.createElement("div");
      doneSummary.className = "persistent-done-summary";
      doneSummary.hidden = true;
      const doneBadge = document.createElement("span");
      doneBadge.className = "persistent-phase-badge";
      const doneMeta = document.createElement("span");
      doneMeta.className = "persistent-done-meta";
      const doneInspect = document.createElement("button");
      doneInspect.type = "button";
      doneInspect.className = "persistent-done-btn";
      doneInspect.textContent = "상세";
      doneInspect.addEventListener("click", () => openStatusInspector(run.id));
      doneSummary.append(doneBadge, doneMeta, doneInspect);

      // Natural conversational stream in the main chat column
      const stream = document.createElement("div");
      stream.className = "persistent-chat-stream";
      stream.hidden = true;
      const feedList = document.createElement("div");
      feedList.className = "persistent-feed-list";
      const liveDraft = document.createElement("div");
      liveDraft.className = "persistent-live-draft markdown";
      liveDraft.hidden = true;
      stream.append(feedList, liveDraft);

      entry = {
        doneSummary, doneBadge, doneMeta, stream, feedList, liveDraft,
        article, run, feedSig: "", liveDraftText: "", lastDraftRender: 0,
      };
      mounted.set(run.id, entry);
      card.querySelector(".agent-progress-row")?.after(doneSummary);
      if (article) {
        const msgContent = article.querySelector(".message-content");
        if (msgContent) msgContent.before(stream);
        else article.append(stream);
      }
    } else {
      entry.run = run;
      entry.article = article || entry.article;
      if (!entry.doneSummary.isConnected) {
        card.querySelector(".agent-progress-row")?.after(entry.doneSummary);
      }
      if (entry.article && !entry.stream.isConnected) {
        const msgContent = entry.article.querySelector(".message-content");
        if (msgContent) msgContent.before(entry.stream);
        else entry.article.append(entry.stream);
      }
    }
    updateEntry(entry);
  }

  /* 6. Send Live Message from the Normal Main Chat Composer (#prompt) */
  async function sendLiveMessage(chatId, text, options = {}) {
    const run = activeByChat.get(chatId);
    if (!run || terminal.has(run.status)) {
      throw new Error("현재 실행 중인 작업이 없습니다.");
    }
    const interruptNow = !!options.interruptNow || !!run.persistent?.paused;
    if (run.persistent) {
      const data = await window.GPTAgent.api(`/api/runs/${encodeURIComponent(run.id)}/persistent/steer`, {
        message: text,
        interrupt_now: interruptNow,
        resume: true,
      });
      const entry = mounted.get(run.id);
      if (entry && data?.persistent) {
        entry.run.persistent = data.persistent;
        if (interruptNow) {
          entry.liveDraftText = "";
          renderLiveDraft(entry, true);
        }
        updateEntry(entry);
      }
      renderDock();
      return data?.persistent;
    }
    const data = await window.GPTAgent.api(`/api/runs/${encodeURIComponent(run.id)}/steer`, {
      message: text,
      interrupt_now: interruptNow,
    });
    if (Array.isArray(data?.pending)) run.liveSteers = data.pending;
    renderDock();
    return data;
  }

  /* 7. Status Inspector Modal */
  async function renderStatusInspector() {
    if (!inspectRunId) return;
    const notice = $("persistent-status-notice");
    try {
      const data = await window.GPTAgent.api(`/api/runs/${encodeURIComponent(inspectRunId)}/persistent`);
      const p = data.persistent;
      const run = data.run;
      const tasks = data.tasks || [];
      if (!p) {
        $("persistent-status-meta").textContent = "Persistent 상태 정보가 없습니다.";
        return;
      }
      const done = terminal.has(run.status);
      $("persistent-status-meta").textContent =
        `${phaseLabel[p.phase] || p.phase} · 반복 ${p.iteration}/${p.max_iterations} · 진행률 ${p.progress_percent}% · 경과 ${fmtDuration(p.elapsed_seconds)} / 남음 ${fmtDuration(p.remaining_seconds)} · 모델 ${run.model} (${run.reasoning_effort})`;

      const body = $("persistent-status-body");
      body.replaceChildren();

      const info = document.createElement("section");
      info.className = "persistent-section-card";
      info.innerHTML = `
        <h3>실행 요약</h3>
        <div class="persistent-goal-summary">
          <div><strong>목표(프롬프트)</strong><span></span></div>
          <div><strong>현재 전략</strong><span></span></div>
          <div><strong>토큰 사용</strong><span></span></div>
        </div>
      `;
      const spans = info.querySelectorAll(".persistent-goal-summary span");
      spans[0].textContent = p.goal || "(없음)";
      spans[1].textContent = p.current_strategy || p.direction || "프롬프트 기준 자율 진행";
      const costSuffix = fmtUsd(run.usage?.estimated_usd);
      const capSuffix = p.max_cost_usd ? ` / 한도 $${Number(p.max_cost_usd).toFixed(2)}` : "";
      spans[2].textContent = `${(run.usage?.total_tokens || 0).toLocaleString()} 토큰 (입력 ${(run.usage?.input_tokens || 0).toLocaleString()} · 출력 ${(run.usage?.output_tokens || 0).toLocaleString()})${costSuffix ? ` · ${costSuffix}${capSuffix}` : ""}`;

      if (!done) {
        const ctrlRow = document.createElement("div");
        ctrlRow.className = "persistent-steer-actions";
        const pauseToggle = document.createElement("button");
        pauseToggle.type = "button";
        pauseToggle.className = "persistent-btn-secondary";
        pauseToggle.textContent = p.paused ? "실행 재개" : "일시 정지 (토큰 미사용)";
        pauseToggle.onclick = async () => {
          await togglePauseForRun(activeByChat.get(run.chat_id) || { id: inspectRunId, persistent: p });
          await renderStatusInspector();
        };
        ctrlRow.append(pauseToggle);
        info.append(ctrlRow);
      }
      body.append(info);

      if (tasks.length) {
        const sub = document.createElement("section");
        sub.className = "persistent-section-card";
        const h = document.createElement("h3");
        h.textContent = `서브에이전트 (${tasks.length})`;
        sub.append(h);
        for (const t of tasks) {
          const row = document.createElement("div");
          row.className = "persistent-steer-entry";
          const left = document.createElement("span");
          left.textContent = `${t.role || t.task_key} · ${t.model} (${t.permission_tier === "write" ? "쓰기" : "읽기"})`;
          const right = document.createElement("small");
          right.textContent = `${t.status} · ${(t.usage?.total_tokens || 0).toLocaleString()} 토큰`;
          row.append(left, right);
          sub.append(row);
        }
        body.append(sub);
      }

      if (p.steerings && p.steerings.length) {
        const stSec = document.createElement("section");
        stSec.className = "persistent-section-card";
        const h = document.createElement("h3");
        h.textContent = `실행 중 사용자 메시지 (${p.steerings.length})`;
        stSec.append(h);
        for (const s of p.steerings.slice().reverse()) {
          const row = document.createElement("div");
          row.className = "persistent-steer-entry";
          const text = document.createElement("span");
          text.textContent = s.message;
          const meta = document.createElement("small");
          meta.textContent = s.status === "applied" ? `반복 ${s.applied_at_iteration || "?"} 반영됨` : "반영 대기 중";
          row.append(text, meta);
          stSec.append(row);
        }
        body.append(stSec);
      }

      const evSec = document.createElement("section");
      evSec.className = "persistent-section-card";
      const evHead = document.createElement("h3");
      evHead.textContent = `자체 평가 및 피벗 기록 (${(p.evaluations || []).length})`;
      evSec.append(evHead);
      if (p.evaluations && p.evaluations.length) {
        const list = document.createElement("div");
        list.className = "persistent-status-evals";
        for (const ev of p.evaluations.slice().reverse()) {
          list.append(renderMilestone({ ...ev, text: ev.summary, meta: ev }, p.max_iterations, true));
        }
        evSec.append(list);
      } else {
        const empty = document.createElement("p");
        empty.className = "persistent-steer-status";
        empty.textContent = "아직 완료된 자체 평가가 없습니다. 첫 번째 반복이 끝나면 평가 결과가 표시됩니다.";
        evSec.append(empty);
      }
      body.append(evSec);

      notice.textContent = `마지막 갱신 ${new Date().toLocaleTimeString("ko-KR")}`;
      notice.classList.remove("is-error");
      if (done && inspectTimer) {
        clearInterval(inspectTimer);
        inspectTimer = null;
      }
    } catch (err) {
      notice.textContent = err.message || "상태를 불러오지 못했습니다.";
      notice.classList.add("is-error");
    }
  }

  function openStatusInspector(runId) {
    inspectRunId = runId;
    statusDialog.showModal();
    renderStatusInspector();
    clearInterval(inspectTimer);
    inspectTimer = setInterval(() => {
      if (statusDialog.open && inspectRunId) renderStatusInspector();
    }, 3000);
  }

  function closeStatusInspector() {
    clearInterval(inspectTimer);
    inspectTimer = null;
    inspectRunId = null;
    statusDialog.close();
  }
  $("close-persistent-status").addEventListener("click", closeStatusInspector);
  $("persistent-status-close-btn").addEventListener("click", closeStatusInspector);
  $("persistent-status-refresh").addEventListener("click", renderStatusInspector);
  statusDialog.addEventListener("close", () => { clearInterval(inspectTimer); inspectTimer = null; });

  window.addEventListener("gpt-agent-ready", loadSettings);
  window.addEventListener("gpt-agent-chat", ({ detail }) => {
    currentDockChatId = detail?.chatId || null;
    renderDock();
  });
  window.addEventListener("gpt-agent-run-started", ({ detail }) => {
    if (detail?.run) syncActiveRegistry(detail.run);
  });
  window.addEventListener("gpt-agent-event", ({ detail }) => {
    const { run, event } = detail;
    const entry = mounted.get(run.id);
    if (event.type === "settled") {
      if (entry) {
        Object.assign(entry.run, event.data);
        updateEntry(entry);
      } else if (event.data) {
        syncActiveRegistry(event.data);
      }
      return;
    }
    if (run && !terminal.has(run.status) && !activeByChat.has(run.chat_id)) {
      syncActiveRegistry(run);
    }
    if (event.type === "run.steered") {
      const tracked = activeByChat.get(run.chat_id);
      if (tracked && tracked.id === run.id && Array.isArray(event.data?.pending)) {
        tracked.liveSteers = event.data.pending;
        renderDock();
      }
      return;
    }
    if (event.type === "usage") {
      const tracked = activeByChat.get(run.chat_id);
      if (tracked && tracked.id === run.id && event.data) {
        tracked.usage = tracked.usage || {};
        if (typeof event.data.run_estimated_usd === "number") {
          tracked.usage.estimated_usd = event.data.run_estimated_usd;
        }
        renderDock();
      }
    }
    if (!run.persistent && !entry) return;
    if (event.type === "persistent.state" || event.type === "persistent.evaluation" || event.type === "persistent.steered") {
      if (run) run.persistent = event.data;
      if (entry) {
        entry.run.persistent = event.data;
        const feedLen = (event.data.feed || []).length;
        if (feedLen > (entry.lastFeedLen || 0)) {
          entry.lastFeedLen = feedLen;
          entry.liveDraftText = "";
          renderLiveDraft(entry, true);
        }
        updateEntry(entry);
      } else {
        syncActiveRegistry(run);
      }
      return;
    }
    if (entry && event.type === "round.start") {
      entry.liveDraftText = "";
      renderLiveDraft(entry, true);
      return;
    }
    if (entry && event.type === "text.delta" && typeof event.data?.text === "string") {
      entry.liveDraftText += event.data.text;
      renderLiveDraft(entry, false);
    }
  });

  window.GPTPersistent = {
    mount,
    openSettings,
    openStatusInspector,
    sendLiveMessage,
    enqueueFollowUp,
    shiftFollowUp,
    syncLiveDock(chatId) {
      currentDockChatId = chatId || null;
      renderDock();
    },
    activeRunForChat(chatId) {
      const run = activeByChat.get(chatId);
      if (!run || terminal.has(run.status)) return null;
      return run;
    },
    payloadForSubmit() {
      if (!activeEnabled) return null;
      return { ...settings, enabled: true, goal: "", direction: "" };
    },
    isEnabled() {
      return activeEnabled;
    },
  };
})();
