/* Persistent Goal Loop UI: dedicated settings window, composer controls, live status & steering. */
"use strict";
(() => {
  const $ = id => document.getElementById(id);
  const terminal = new Set(["completed", "failed", "cancelled", "recovery_required", "budget_exhausted"]);
  const phaseLabel = {
    initializing: "초기화 중",
    executing: "실행 중",
    evaluating: "자체 평가 중",
    pivoting: "방향 전환(Pivot)",
    waiting_children: "서브에이전트 대기",
    paused: "일시 정지",
    achieved: "목표 달성",
    stopped: "중단됨",
    budget_exhausted: "반복·시간 한도 도달",
    blocked: "사용자 확인 필요",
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
  const mounted = new Map();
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

  /* 1. Mount Composer Controls + Mission Strip + Sidebar Shortcut */
  const tools = document.querySelector(".composer-tools");
  const composerForm = $("composer");
  const sidebarSettingsBtn = $("settings");

  const composerGroup = document.createElement("div");
  composerGroup.id = "persistent-composer-group";
  composerGroup.className = "persistent-composer-group";
  composerGroup.innerHTML = `
    <label class="worker-chat-toggle persistent-chat-toggle" title="목표 달성까지 자동 반복 · 자체 평가 · 방향 전환(Pivot) 실행">
      <input id="use-persistent" type="checkbox" role="switch">
      <span>∞ Persistent</span>
    </label>
    <button id="open-persistent-settings" class="persistent-gear-btn" type="button" title="Persistent 전용 설정 창 열기" aria-label="Persistent 설정">설정</button>
  `;
  if (tools) tools.append(composerGroup);

  const missionBar = document.createElement("div");
  missionBar.id = "persistent-mission-bar";
  missionBar.className = "persistent-mission-bar";
  missionBar.hidden = true;
  missionBar.innerHTML = `
    <div class="persistent-mission-bar-info">
      <strong>∞ Persistent 활성</strong>
      <span id="persistent-mission-summary" class="persistent-mission-bar-meta"></span>
    </div>
    <button id="edit-persistent-mission" type="button">목표 · 방향 설정</button>
  `;
  if (composerForm) composerForm.before(missionBar);

  const sidebarBtn = document.createElement("button");
  sidebarBtn.id = "sidebar-persistent";
  sidebarBtn.className = "sidebar-action";
  sidebarBtn.type = "button";
  sidebarBtn.innerHTML = '<span aria-hidden="true">∞</span> Persistent 설정 <small id="persistent-sidebar-badge" class="persistent-mini-badge" hidden>ON</small>';
  if (sidebarSettingsBtn) sidebarSettingsBtn.before(sidebarBtn);

  /* 2. Dedicated Persistent Settings Dialog */
  const settingsDialog = document.createElement("dialog");
  settingsDialog.id = "persistent-dialog";
  settingsDialog.className = "persistent-dialog";
  settingsDialog.setAttribute("aria-labelledby", "persistent-dialog-title");
  settingsDialog.innerHTML = `
    <form id="persistent-settings-form" class="persistent-dialog-shell" autocomplete="off">
      <header class="persistent-dialog-header">
        <div>
          <h2 id="persistent-dialog-title">∞ Persistent 실행 설정</h2>
          <p class="persistent-dialog-subtitle">일반 모델(예: GPT-6.1 Sol xhigh)로 목표 달성까지 실행 → 자체 평가 → 방향 전환(Pivot) 루프를 자동 수행합니다.</p>
        </div>
        <button id="close-persistent-dialog" class="icon-button" type="button" aria-label="Persistent 설정 닫기">×</button>
      </header>
      <div class="persistent-dialog-body">
        <section class="persistent-section-card">
          <label class="persistent-switch-row">
            <span>Persistent 모드 활성화<small>다음 요청부터 목표 지점과 진행 방향성 기반의 반복 루프로 실행합니다.</small></span>
            <input id="p-enabled" type="checkbox" role="switch">
          </label>
        </section>

        <section class="persistent-section-card">
          <h3>목표 지점 및 초기 진행 방향성</h3>
          <label class="persistent-field">
            <span>목표 지점 및 완료 기준 (선택)</span>
            <textarea id="p-goal" rows="3" maxlength="8000" placeholder="예: 모든 테스트 통과 및 UI 동작 검증 완료. 비워두면 채팅에 입력한 요청을 목표로 자동 설정합니다."></textarea>
            <small>모델과 자체 평가기가 매 반복마다 이 목표값에 도달했는지 점검합니다.</small>
          </label>
          <label class="persistent-field">
            <span>초기 진행 방향성 및 제약 사항 (선택)</span>
            <textarea id="p-direction" rows="3" maxlength="8000" placeholder="예: 기존 API 하위 호환 유지, 작은 단위로 검증하며 구현, 막히면 대안 아키텍처로 전환"></textarea>
            <small>실행 중 언제든 인터럽트해 방향성을 실시간 수정할 수 있습니다.</small>
          </label>
        </section>

        <section class="persistent-section-card">
          <h3>반복 및 실행 시간 예산</h3>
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
            <button type="button" data-minutes="30">30분</button>
            <button type="button" data-minutes="120">2시간</button>
            <button type="button" data-minutes="360">6시간</button>
            <button type="button" data-minutes="720">12시간</button>
            <button type="button" data-minutes="1440">24시간</button>
          </div>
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
              <small>독립 평가는 자기 코드에 대한 관대한 편향을 줄입니다.</small>
            </label>
            <label class="persistent-field">
              <span>연속 정체 시 자동 피벗</span>
              <input id="p-stalls" type="number" min="1" max="10" required>
              <small>진척 없는 반복이 N회 연속이면 전략 전환 강제</small>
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

  /* 3. Dedicated Live Status & Interrupt Inspector Dialog */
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
    const badge = $("persistent-sidebar-badge");
    if (badge) badge.hidden = !activeEnabled;
    missionBar.hidden = !activeEnabled;
    if (activeEnabled) {
      const parts = [
        `최대 ${settings.max_iterations}회 반복`,
        `${settings.max_minutes}분`,
        settings.allow_subagents ? "서브에이전트 허용" : "단독 실행",
      ];
      if (settings.goal) parts.unshift(`목표: ${settings.goal.slice(0, 48)}${settings.goal.length > 48 ? "…" : ""}`);
      if (settings.direction) parts.push(`방향: ${settings.direction.slice(0, 36)}${settings.direction.length > 36 ? "…" : ""}`);
      $("persistent-mission-summary").textContent = parts.join(" · ");
    }
  }

  function fillSettingsForm(val) {
    $("p-enabled").checked = !!val.enabled;
    $("p-goal").value = val.goal || "";
    $("p-direction").value = val.direction || "";
    $("p-max-iter").value = val.max_iterations;
    $("p-max-steps").value = val.max_steps_per_iteration;
    $("p-max-min").value = val.max_minutes;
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
      goal: $("p-goal").value.trim(),
      direction: $("p-direction").value.trim(),
      max_iterations: Number($("p-max-iter").value),
      max_steps_per_iteration: Number($("p-max-steps").value),
      max_minutes: Number($("p-max-min").value),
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
      $("persistent-model-datalist").replaceChildren(...(data.models || []).map(m => new Option(m.id, m.id)));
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
  $("edit-persistent-mission")?.addEventListener("click", openSettings);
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
      setTimeout(() => { if (settingsDialog.open) settingsDialog.close(); }, 300);
    } catch (err) {
      status.textContent = err.message || "저장에 실패했습니다.";
      status.classList.add("is-error");
    } finally {
      submitBtn.disabled = false;
    }
  });

  /* 4. Live Persistent Card inside .agent-work-progress */
  function renderEvalItem(ev) {
    const item = document.createElement("article");
    item.className = "persistent-eval-item";
    item.dataset.verdict = ev.verdict;
    const head = document.createElement("div");
    head.className = "persistent-eval-head";
    const left = document.createElement("strong");
    left.textContent = `반복 ${ev.iteration} · ${verdictLabel[ev.verdict] || ev.verdict} (${ev.progress_percent}%)`;
    const right = document.createElement("small");
    right.textContent = ev.created_at ? new Date(ev.created_at).toLocaleTimeString("ko-KR", { hour: "2-digit", minute: "2-digit", second: "2-digit" }) : "";
    head.append(left, right);
    item.append(head);

    const summary = document.createElement("div");
    summary.textContent = ev.summary;
    item.append(summary);

    if (ev.pivot_reason) {
      const pivot = document.createElement("div");
      pivot.className = "persistent-eval-pivot";
      pivot.textContent = `↻ 피벗 사유: ${ev.pivot_reason}`;
      item.append(pivot);
    }
    if (ev.gaps && ev.gaps.length) {
      const gaps = document.createElement("div");
      gaps.textContent = "남은 과제: " + ev.gaps.join(" / ");
      item.append(gaps);
    }
    if (ev.next_direction && ev.verdict !== "achieved") {
      const next = document.createElement("div");
      next.className = "persistent-eval-next";
      next.textContent = `→ 다음 방향: ${ev.next_direction}`;
      item.append(next);
    }
    return item;
  }

  function renderSteerEntries(container, steerings) {
    container.replaceChildren();
    if (!steerings || !steerings.length) {
      container.hidden = true;
      return;
    }
    container.hidden = false;
    for (const s of steerings.slice(-5).reverse()) {
      const row = document.createElement("div");
      row.className = "persistent-steer-entry";
      const text = document.createElement("span");
      text.textContent = `인터럽트 지시: ${s.message}`;
      const meta = document.createElement("small");
      meta.textContent = s.status === "applied" ? `반복 ${s.applied_at_iteration || "?"} 반영됨` : "반영 대기 중";
      row.append(text, meta);
      container.append(row);
    }
  }

  function buildSteerBox(runId, getState, onUpdated) {
    const box = document.createElement("div");
    box.className = "persistent-steer-box";
    const row = document.createElement("div");
    row.className = "persistent-steer-row";
    const input = document.createElement("input");
    input.type = "text";
    input.maxLength = 8000;
    input.placeholder = "실행 중 인터럽트 · 방향 수정, 우선순위 변경, 피드백 입력…";
    input.setAttribute("aria-label", "방향 수정 지시 입력");

    const toggleExtra = document.createElement("button");
    toggleExtra.type = "button";
    toggleExtra.className = "persistent-btn-secondary";
    toggleExtra.textContent = "목표·방향 편집";

    const extra = document.createElement("div");
    extra.className = "persistent-steer-extra";
    extra.hidden = true;
    const goalField = document.createElement("label");
    goalField.className = "persistent-field";
    goalField.innerHTML = '<span>목표 수정 (선택)</span><textarea rows="2" maxlength="8000"></textarea>';
    const dirField = document.createElement("label");
    dirField.className = "persistent-field";
    dirField.innerHTML = '<span>진행 방향성 수정 (선택)</span><textarea rows="2" maxlength="8000"></textarea>';
    extra.append(goalField, dirField);

    toggleExtra.addEventListener("click", () => {
      extra.hidden = !extra.hidden;
      if (!extra.hidden) {
        const st = getState();
        goalField.querySelector("textarea").value = st?.goal || "";
        dirField.querySelector("textarea").value = st?.direction || "";
      }
    });

    const actions = document.createElement("div");
    actions.className = "persistent-steer-actions";
    const btnNow = document.createElement("button");
    btnNow.type = "button";
    btnNow.className = "persistent-btn-primary";
    btnNow.textContent = "즉시 방향 수정 (인터럽트)";
    const btnQueue = document.createElement("button");
    btnQueue.type = "button";
    btnQueue.className = "persistent-btn-secondary";
    btnQueue.textContent = "다음 단계에 반영";
    const status = document.createElement("p");
    status.className = "persistent-steer-status";
    status.setAttribute("role", "status");

    async function sendSteer(interruptNow) {
      const msg = input.value.trim();
      const goalVal = extra.hidden ? undefined : goalField.querySelector("textarea").value.trim();
      const dirVal = extra.hidden ? undefined : dirField.querySelector("textarea").value.trim();
      if (!msg && goalVal === undefined && dirVal === undefined) {
        status.textContent = "방향 수정 내용이나 목표를 입력하세요.";
        status.classList.add("is-error");
        input.focus();
        return;
      }
      btnNow.disabled = btnQueue.disabled = true;
      status.classList.remove("is-error");
      status.textContent = interruptNow ? "즉시 인터럽트 전송 중…" : "방향 수정 예약 중…";
      try {
        const body = { message: msg, interrupt_now: interruptNow, resume: true };
        if (goalVal !== undefined) body.goal = goalVal;
        if (dirVal !== undefined) body.direction = dirVal;
        const data = await window.GPTAgent.api(`/api/runs/${encodeURIComponent(runId)}/persistent/steer`, body);
        input.value = "";
        extra.hidden = true;
        status.textContent = interruptNow ? "인터럽트 전달됨 · 새 방향으로 즉시 전환합니다." : "다음 단계/평가에 반영되도록 예약했습니다.";
        if (onUpdated && data?.persistent) onUpdated(data.persistent);
      } catch (err) {
        status.textContent = err.message || "방향 수정 요청 실패";
        status.classList.add("is-error");
      } finally {
        btnNow.disabled = btnQueue.disabled = false;
      }
    }

    btnNow.addEventListener("click", () => sendSteer(true));
    btnQueue.addEventListener("click", () => sendSteer(false));
    input.addEventListener("keydown", event => {
      if (event.key === "Enter" && !event.shiftKey) {
        event.preventDefault();
        sendSteer(true);
      }
    });

    row.append(input, toggleExtra);
    actions.append(btnNow, btnQueue);
    box.append(row, extra, actions, status);
    return box;
  }

  function updateCard(entry) {
    const { run } = entry;
    const p = run.persistent;
    if (!p) return;
    const done = terminal.has(run.status);

    entry.phase.textContent = `∞ ${phaseLabel[p.phase] || p.phase}`;
    entry.phase.dataset.phase = p.phase;
    entry.iter.textContent = `반복 ${p.iteration} / ${p.max_iterations}`;
    entry.pct.textContent = `${p.progress_percent || 0}%`;
    entry.pivots.textContent = `피벗 ${p.pivot_count || 0}회`;
    entry.pivots.hidden = !(p.pivot_count > 0);
    entry.fill.style.width = `${Math.max(0, Math.min(100, p.progress_percent || 0))}%`;

    entry.goalText.textContent = p.goal || "(요청 내용)";
    const activeDir = p.current_strategy || p.direction || "모델 자율 판단";
    entry.dirText.textContent = activeDir;
    entry.pauseNote.textContent = p.paused && p.pause_reason ? `일시 정지 사유: ${p.pause_reason}` : "";
    entry.pauseNote.hidden = !(p.paused && p.pause_reason);

    entry.pauseBtn.hidden = done;
    entry.pauseBtn.textContent = p.paused ? "재개" : "일시 정지";
    entry.steerBox.hidden = done;

    renderSteerEntries(entry.steerHistory, p.steerings);

    const evalKey = (p.evaluations || []).map(e => `${e.iteration}:${e.verdict}:${e.progress_percent}`).join(",");
    if (entry.evalKey !== evalKey) {
      entry.evalKey = evalKey;
      entry.evalList.replaceChildren(...(p.evaluations || []).slice().reverse().map(renderEvalItem));
      entry.evalList.hidden = !(p.evaluations && p.evaluations.length);
    }
  }

  function mount(card, run) {
    if (!run?.persistent) return;
    let entry = mounted.get(run.id);
    if (!entry) {
      const root = document.createElement("section");
      root.className = "persistent-live-card";
      root.setAttribute("aria-label", "Persistent 진행 및 방향 제어");

      const top = document.createElement("div");
      top.className = "persistent-live-top";
      const badges = document.createElement("div");
      badges.className = "persistent-live-badges";
      const phase = document.createElement("span");
      phase.className = "persistent-phase-badge";
      const iter = document.createElement("span");
      iter.className = "persistent-metric-chip";
      const pct = document.createElement("span");
      pct.className = "persistent-metric-chip";
      const pivots = document.createElement("span");
      pivots.className = "persistent-metric-chip";
      badges.append(phase, iter, pct, pivots);

      const controls = document.createElement("div");
      controls.className = "persistent-live-controls";
      const inspectBtn = document.createElement("button");
      inspectBtn.type = "button";
      inspectBtn.textContent = "상태 상세";
      inspectBtn.addEventListener("click", () => openStatusInspector(run.id));

      const pauseBtn = document.createElement("button");
      pauseBtn.type = "button";
      pauseBtn.addEventListener("click", async () => {
        const cur = entry.run.persistent;
        pauseBtn.disabled = true;
        try {
          const endpoint = cur?.paused ? "resume" : "pause";
          const data = await window.GPTAgent.api(`/api/runs/${encodeURIComponent(run.id)}/persistent/${endpoint}`, endpoint === "pause" ? { interrupt_now: true } : {});
          if (data?.persistent) {
            entry.run.persistent = data.persistent;
            updateCard(entry);
          }
        } catch (err) {
          alert(err.message || "요청에 실패했습니다.");
        } finally {
          pauseBtn.disabled = false;
        }
      });
      controls.append(inspectBtn, pauseBtn);
      top.append(badges, controls);

      const track = document.createElement("div");
      track.className = "persistent-progress-track";
      const fill = document.createElement("div");
      fill.className = "persistent-progress-fill";
      track.append(fill);

      const summary = document.createElement("div");
      summary.className = "persistent-goal-summary";
      const goalRow = document.createElement("div");
      goalRow.innerHTML = "<strong>목표</strong><span></span>";
      const dirRow = document.createElement("div");
      dirRow.innerHTML = "<strong>현재 방향</strong><span></span>";
      const pauseNote = document.createElement("div");
      pauseNote.className = "persistent-eval-pivot";
      pauseNote.hidden = true;
      summary.append(goalRow, dirRow, pauseNote);

      const steerHistory = document.createElement("div");
      steerHistory.className = "persistent-steer-history";
      steerHistory.hidden = true;

      const evalList = document.createElement("div");
      evalList.className = "persistent-eval-list";
      evalList.hidden = true;

      entry = {
        root, run, phase, iter, pct, pivots, pauseBtn, fill,
        goalText: goalRow.querySelector("span"),
        dirText: dirRow.querySelector("span"),
        pauseNote, steerHistory, evalList, evalKey: "",
      };
      const steerBox = buildSteerBox(run.id, () => entry.run.persistent, next => {
        entry.run.persistent = next;
        updateCard(entry);
      });
      entry.steerBox = steerBox;
      root.append(top, track, summary, steerBox, steerHistory, evalList);
      mounted.set(run.id, entry);
      card.querySelector(".agent-progress-row")?.after(root);
    } else {
      entry.run = run;
      if (!entry.root.isConnected) {
        card.querySelector(".agent-progress-row")?.after(entry.root);
      }
    }
    updateCard(entry);
  }

  /* 5. Live Status Inspector Modal */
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
        <h3>목표 · 방향 · 예산 현황</h3>
        <div class="persistent-goal-summary">
          <div><strong>목표</strong><span></span></div>
          <div><strong>초기 방향</strong><span></span></div>
          <div><strong>현재 전략</strong><span></span></div>
          <div><strong>토큰 사용</strong><span></span></div>
        </div>
      `;
      const spans = info.querySelectorAll(".persistent-goal-summary span");
      spans[0].textContent = p.goal || "(없음)";
      spans[1].textContent = p.direction || "(지정 없음)";
      spans[2].textContent = p.current_strategy || p.direction || "모델 자율 진행";
      spans[3].textContent = `${(run.usage?.total_tokens || 0).toLocaleString()} 토큰 (입력 ${(run.usage?.input_tokens || 0).toLocaleString()} · 출력 ${(run.usage?.output_tokens || 0).toLocaleString()})`;

      if (!done) {
        const ctrlRow = document.createElement("div");
        ctrlRow.className = "persistent-steer-actions";
        const pauseToggle = document.createElement("button");
        pauseToggle.type = "button";
        pauseToggle.className = "persistent-btn-secondary";
        pauseToggle.textContent = p.paused ? "실행 재개" : "일시 정지";
        pauseToggle.onclick = async () => {
          const ep = p.paused ? "resume" : "pause";
          await window.GPTAgent.api(`/api/runs/${encodeURIComponent(inspectRunId)}/persistent/${ep}`, ep === "pause" ? { interrupt_now: true } : {});
          await renderStatusInspector();
        };
        ctrlRow.append(pauseToggle);
        info.append(ctrlRow);
        info.append(buildSteerBox(inspectRunId, () => p, () => renderStatusInspector()));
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
        h.textContent = `사용자 인터럽트 / 방향 수정 기록 (${p.steerings.length})`;
        const list = document.createElement("div");
        list.className = "persistent-steer-history";
        renderSteerEntries(list, p.steerings);
        stSec.append(h, list);
        body.append(stSec);
      }

      const evSec = document.createElement("section");
      evSec.className = "persistent-section-card";
      const evHead = document.createElement("h3");
      evHead.textContent = `자체 평가 및 피벗 기록 (${(p.evaluations || []).length})`;
      evSec.append(evHead);
      if (p.evaluations && p.evaluations.length) {
        const list = document.createElement("div");
        list.className = "persistent-eval-list";
        list.style.maxHeight = "none";
        for (const ev of p.evaluations.slice().reverse()) list.append(renderEvalItem(ev));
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
  window.addEventListener("gpt-agent-event", ({ detail }) => {
    const { run, event } = detail;
    if (event.type === "persistent.state" || event.type === "persistent.evaluation" || event.type === "persistent.steered") {
      const entry = mounted.get(run.id);
      if (entry) {
        entry.run.persistent = event.data;
        updateCard(entry);
      }
    }
  });

  window.GPTPersistent = {
    mount,
    openSettings,
    openStatusInspector,
    payloadForSubmit() {
      if (!activeEnabled) return null;
      return { ...settings, enabled: true };
    },
    isEnabled() {
      return activeEnabled;
    },
  };
})();
