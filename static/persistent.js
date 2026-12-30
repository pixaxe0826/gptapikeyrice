/* Persistent Goal Loop UI:
 * - Settings modal ONLY for loop/time/evaluator/subagent parameters (prompt itself is the goal)
 * - Compact 1-line status bar + natural conversational reports directly in the main chat stream
 * - Live chat-like input directly through the normal bottom composer (#prompt) while running
 */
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
  const mounted = new Map();       // runId -> entry
  const activeByChat = new Map();  // chatId -> run object (non-terminal persistent runs)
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

  /* 1. Composer Toggle Pill + Inline Live Delivery Toggle + Sidebar Shortcut */
  const tools = document.querySelector(".composer-tools");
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
  const liveModeToggle = document.createElement("label");
  liveModeToggle.id = "persistent-live-mode";
  liveModeToggle.className = "persistent-live-mode";
  liveModeToggle.hidden = true;
  liveModeToggle.title = "켜면 현재 생성을 즉시 중단하고 메시지를 바로 반영합니다. 끄면 현재 단계 완료 후 다음 단계에 반영합니다.";
  liveModeToggle.innerHTML = `
    <input id="p-live-interrupt" type="checkbox" checked>
    <span>즉시 반영</span>
  `;
  if (tools) tools.append(composerGroup, liveModeToggle);

  const sidebarBtn = document.createElement("button");
  sidebarBtn.id = "sidebar-persistent";
  sidebarBtn.className = "sidebar-action";
  sidebarBtn.type = "button";
  sidebarBtn.innerHTML = '<span aria-hidden="true">∞</span> Persistent 설정 <small id="persistent-sidebar-badge" class="persistent-mini-badge" hidden>ON</small>';
  if (sidebarSettingsBtn) sidebarSettingsBtn.before(sidebarBtn);

  /* 2. Clean Parameter-Only Settings Dialog (no Goal/Direction fields) */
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

  /* 3. Live Status Inspector Modal (accessible from compact status bar) */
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
        ? `${settings.max_iterations}회 · ${fmtMinutesShort(settings.max_minutes)}`
        : "설정";
    }
    const badge = $("persistent-sidebar-badge");
    if (badge) badge.hidden = !activeEnabled;
  }

  function syncLiveComposer(canLiveChat) {
    liveModeToggle.hidden = !canLiveChat;
  }

  function fillSettingsForm(val) {
    $("p-enabled").checked = !!val.enabled;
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
      goal: "",
      direction: "",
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

  /* 4. Conversational Feed Rendering inside Main Chat Stream */
  function buildFallbackFeed(p) {
    const items = [];
    for (const s of p.steerings || []) {
      items.push({
        id: `steer-${s.id || s.created_at}`,
        kind: "user",
        iteration: s.applied_at_iteration || 1,
        text: s.message || "",
        meta: { status: s.status, applied_at_iteration: s.applied_at_iteration },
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

  function renderEvalCard(ev, maxIter) {
    const meta = ev.meta || ev;
    const verdict = meta.verdict || "continue";
    const pct = meta.progress_percent ?? 0;
    const item = document.createElement("article");
    item.className = "persistent-msg-eval";
    item.dataset.verdict = verdict;

    const head = document.createElement("div");
    head.className = "persistent-msg-eval-head";
    const title = document.createElement("strong");
    const prefix = verdict === "pivot" ? "↻ " : "";
    const iterText = maxIter ? `반복 ${ev.iteration}/${maxIter}` : `반복 ${ev.iteration}`;
    title.textContent = `${prefix}${iterText} 자체 평가 · ${verdictLabel[verdict] || verdict} (${pct}%)`;
    const time = document.createElement("small");
    time.textContent = ev.created_at
      ? new Date(ev.created_at).toLocaleTimeString("ko-KR", { hour: "2-digit", minute: "2-digit", second: "2-digit" })
      : "";
    head.append(title, time);
    item.append(head);

    const summary = document.createElement("p");
    summary.className = "persistent-msg-eval-summary";
    summary.textContent = ev.text || ev.summary || "";
    item.append(summary);

    if (meta.pivot_reason) {
      const pivot = document.createElement("p");
      pivot.className = "persistent-msg-eval-pivot";
      pivot.textContent = `피벗 사유: ${meta.pivot_reason}`;
      item.append(pivot);
    }
    if (meta.gaps && meta.gaps.length) {
      const gaps = document.createElement("p");
      gaps.className = "persistent-msg-eval-detail";
      gaps.textContent = `남은 과제: ${meta.gaps.join(" / ")}`;
      item.append(gaps);
    }
    if (meta.next_direction && verdict !== "achieved") {
      const next = document.createElement("p");
      next.className = "persistent-msg-eval-next";
      next.textContent = `다음 방향: ${meta.next_direction}`;
      item.append(next);
    }
    return item;
  }

  function renderFeedItem(item, run, maxIter) {
    if (item.kind === "user") {
      const wrap = document.createElement("div");
      wrap.className = "persistent-msg-user-wrap";
      const bubble = document.createElement("div");
      bubble.className = "persistent-msg-user";
      bubble.textContent = item.text || "";
      const meta = document.createElement("small");
      meta.className = "persistent-msg-user-meta";
      const st = item.meta?.status;
      meta.textContent = st === "applied"
        ? `반복 ${item.meta?.applied_at_iteration || item.iteration || "?"} 반영됨`
        : "전달됨 · 반영 대기 중";
      wrap.append(bubble, meta);
      return wrap;
    }

    if (item.kind === "eval" || item.kind === "pivot") {
      return renderEvalCard(item, maxIter);
    }

    const block = document.createElement("div");
    block.className = "persistent-msg-assistant";
    if (item.meta?.stage === "iteration_report") {
      const tag = document.createElement("div");
      tag.className = "persistent-msg-eyebrow";
      tag.textContent = `반복 ${item.iteration}/${maxIter} 보고`;
      block.append(tag);
    }
    const body = document.createElement("div");
    body.className = "markdown";
    renderMarkdown(body, item.text || "", true, { chatId: run.chat_id, messageId: run.answer_id });
    block.append(body);
    return block;
  }

  function syncActiveRegistry(run) {
    const isActive = !!(run && run.persistent && !terminal.has(run.status));
    if (isActive) {
      activeByChat.set(run.chat_id, run);
    } else if (run && activeByChat.get(run.chat_id)?.id === run.id) {
      activeByChat.delete(run.chat_id);
    }
    notifySync();
  }

  function updateEntry(entry) {
    const { run } = entry;
    const p = run.persistent;
    if (!p) return;
    const done = terminal.has(run.status);
    syncActiveRegistry(run);

    // 1. Compact 1-line status bar
    entry.phase.textContent = `∞ ${phaseLabel[p.phase] || p.phase}`;
    entry.phase.dataset.phase = p.phase;
    entry.iter.textContent = `반복 ${p.iteration}/${p.max_iterations}`;
    entry.pct.textContent = `${p.progress_percent || 0}%`;
    entry.pivots.textContent = `피벗 ${p.pivot_count || 0}회`;
    entry.pivots.hidden = !(p.pivot_count > 0);
    entry.fill.style.width = `${Math.max(0, Math.min(100, p.progress_percent || 0))}%`;
    entry.pauseBtn.hidden = done;
    entry.pauseBtn.textContent = p.paused ? "재개" : "일시 정지";
    entry.pauseNote.textContent = p.paused
      ? `${p.pause_reason || "일시 정지됨"} · 아래 대화 입력창에 지시를 보내면 바로 재개됩니다.`
      : "";
    entry.pauseNote.hidden = !p.paused || done;

    // 2. Conversational feed right in the main chat column
    const rawFeed = Array.isArray(p.feed) && p.feed.length ? p.feed : buildFallbackFeed(p);
    let visibleFeed = rawFeed;
    const finalContent = (run.content || entry.article?.querySelector(".message-content")?.textContent || "").trim();
    if (done && finalContent && rawFeed.length) {
      // Avoid duplicating the final iteration's text that is already shown in .message-content
      const lastAssistantIdx = [...rawFeed].map((it, idx) => ({ it, idx }))
        .reverse()
        .find(({ it }) => it.kind === "assistant" && it.meta?.stage === "iteration_report")?.idx;
      if (lastAssistantIdx !== undefined) {
        const candidate = (rawFeed[lastAssistantIdx].text || "").trim();
        const prefix = candidate.slice(0, 80);
        if (prefix && finalContent.includes(prefix)) {
          visibleFeed = rawFeed.filter((_, idx) => idx !== lastAssistantIdx);
        }
      }
    }

    const feedSig = `${done ? 1 : 0}|` + visibleFeed.map(it =>
      `${it.id}:${it.kind}:${it.meta?.status || ""}:${(it.text || "").length}`
    ).join(",");

    const wasNear = nearBottom();
    if (entry.feedSig !== feedSig) {
      entry.feedSig = feedSig;
      entry.feedList.replaceChildren(...visibleFeed.map(it => renderFeedItem(it, run, p.max_iterations)));
    }

    if (done) {
      entry.liveDraftText = "";
      entry.liveDraft.hidden = true;
      entry.liveDraft.replaceChildren();
    }

    // Keep a subtle live activity indicator at the bottom of the stream while running
    entry.liveFooter.hidden = done;
    if (!done) {
      entry.liveFooterDot.classList.toggle("is-paused", !!p.paused);
      entry.liveFooterText.textContent = p.paused
        ? `일시 정지됨 · 반복 ${p.iteration}/${p.max_iterations} (${p.progress_percent || 0}%)`
        : `${phaseLabel[p.phase] || p.phase} · 반복 ${p.iteration}/${p.max_iterations} (${p.progress_percent || 0}%)`;
      entry.liveFooterPause.textContent = p.paused ? "재개" : "일시 정지";
    }

    const hasStreamContent = visibleFeed.length > 0 || !!entry.liveDraftText;
    entry.stream.hidden = !hasStreamContent && done;

    // While actively streaming in .persistent-chat-stream, hide empty .message-content thinking dots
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

  function mount(card, run) {
    if (!run?.persistent) return;
    const article = card.closest(".message.assistant");
    let entry = mounted.get(run.id);
    if (!entry) {
      // Compact 1-line status strip inside .agent-work-progress
      const bar = document.createElement("section");
      bar.className = "persistent-live-bar";
      bar.setAttribute("aria-label", "Persistent 진행 상태");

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
      const pauseBtn = document.createElement("button");
      pauseBtn.type = "button";
      pauseBtn.addEventListener("click", async () => {
        const cur = entry.run.persistent;
        pauseBtn.disabled = true;
        try {
          const endpoint = cur?.paused ? "resume" : "pause";
          const data = await window.GPTAgent.api(
            `/api/runs/${encodeURIComponent(run.id)}/persistent/${endpoint}`,
            endpoint === "pause" ? { interrupt_now: true } : {},
          );
          if (data?.persistent) {
            entry.run.persistent = data.persistent;
            updateEntry(entry);
          }
        } catch (err) {
          alert(err.message || "요청에 실패했습니다.");
        } finally {
          pauseBtn.disabled = false;
        }
      });

      const inspectBtn = document.createElement("button");
      inspectBtn.type = "button";
      inspectBtn.textContent = "상세";
      inspectBtn.addEventListener("click", () => openStatusInspector(run.id));
      controls.append(pauseBtn, inspectBtn);
      top.append(badges, controls);

      const pauseNote = document.createElement("div");
      pauseNote.className = "persistent-pause-note";
      pauseNote.hidden = true;

      const track = document.createElement("div");
      track.className = "persistent-progress-track";
      const fill = document.createElement("div");
      fill.className = "persistent-progress-fill";
      track.append(fill);

      bar.append(top, pauseNote, track);

      // Natural conversational stream right in the main chat column (after .agent-work-progress, before .message-content)
      const stream = document.createElement("div");
      stream.className = "persistent-chat-stream";
      stream.hidden = true;
      const feedList = document.createElement("div");
      feedList.className = "persistent-feed-list";
      const liveDraft = document.createElement("div");
      liveDraft.className = "persistent-live-draft markdown";
      liveDraft.hidden = true;
      const liveFooter = document.createElement("div");
      liveFooter.className = "persistent-live-footer";
      liveFooter.hidden = true;
      const liveFooterDot = document.createElement("span");
      liveFooterDot.className = "persistent-pulse-dot";
      liveFooterDot.setAttribute("aria-hidden", "true");
      const liveFooterText = document.createElement("span");
      liveFooterText.className = "persistent-live-footer-text";
      const liveFooterPause = document.createElement("button");
      liveFooterPause.type = "button";
      liveFooterPause.className = "persistent-link-btn";
      liveFooterPause.addEventListener("click", () => pauseBtn.click());
      const liveFooterInspect = document.createElement("button");
      liveFooterInspect.type = "button";
      liveFooterInspect.className = "persistent-link-btn";
      liveFooterInspect.textContent = "상세";
      liveFooterInspect.addEventListener("click", () => openStatusInspector(run.id));
      liveFooter.append(liveFooterDot, liveFooterText, liveFooterPause, liveFooterInspect);
      stream.append(feedList, liveDraft, liveFooter);

      entry = {
        bar, stream, feedList, liveDraft, liveFooter, liveFooterDot, liveFooterText, liveFooterPause,
        article, run, phase, iter, pct, pivots, pauseBtn, pauseNote, fill,
        feedSig: "", liveDraftText: "", lastDraftRender: 0,
      };
      mounted.set(run.id, entry);
      card.querySelector(".agent-progress-row")?.after(bar);
      if (article) {
        const msgContent = article.querySelector(".message-content");
        if (msgContent) msgContent.before(stream);
        else article.append(stream);
      }
    } else {
      entry.run = run;
      entry.article = article || entry.article;
      if (!entry.bar.isConnected) {
        card.querySelector(".agent-progress-row")?.after(entry.bar);
      }
      if (entry.article && !entry.stream.isConnected) {
        const msgContent = entry.article.querySelector(".message-content");
        if (msgContent) msgContent.before(entry.stream);
        else entry.article.append(entry.stream);
      }
    }
    updateEntry(entry);
  }

  /* 5. Send Live Message from the Normal Main Chat Composer (#prompt) */
  async function sendLiveMessage(chatId, text) {
    const run = activeByChat.get(chatId);
    if (!run || terminal.has(run.status)) {
      throw new Error("현재 실행 중인 Persistent 작업이 없습니다.");
    }
    const interruptNow = $("p-live-interrupt") ? $("p-live-interrupt").checked : true;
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
    return data?.persistent;
  }

  /* 6. Status Inspector Modal */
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
      spans[2].textContent = `${(run.usage?.total_tokens || 0).toLocaleString()} 토큰 (입력 ${(run.usage?.input_tokens || 0).toLocaleString()} · 출력 ${(run.usage?.output_tokens || 0).toLocaleString()})`;

      if (!done) {
        const hint = document.createElement("p");
        hint.className = "persistent-steer-status";
        hint.textContent = "실행 중 질문이나 방향 수정은 하단 기본 대화 입력창에서 바로 보낼 수 있습니다.";
        const ctrlRow = document.createElement("div");
        ctrlRow.className = "persistent-steer-actions";
        const pauseToggle = document.createElement("button");
        pauseToggle.type = "button";
        pauseToggle.className = "persistent-btn-secondary";
        pauseToggle.textContent = p.paused ? "실행 재개" : "일시 정지";
        pauseToggle.onclick = async () => {
          const ep = p.paused ? "resume" : "pause";
          await window.GPTAgent.api(
            `/api/runs/${encodeURIComponent(inspectRunId)}/persistent/${ep}`,
            ep === "pause" ? { interrupt_now: true } : {},
          );
          await renderStatusInspector();
        };
        ctrlRow.append(pauseToggle);
        info.append(ctrlRow, hint);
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
          list.append(renderEvalCard({ ...ev, text: ev.summary, meta: ev }, p.max_iterations));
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
  window.addEventListener("gpt-agent-run-started", ({ detail }) => {
    if (detail?.run?.persistent) syncActiveRegistry(detail.run);
  });
  window.addEventListener("gpt-agent-event", ({ detail }) => {
    const { run, event } = detail;
    const entry = mounted.get(run.id);
    if (event.type === "settled") {
      if (entry) {
        Object.assign(entry.run, event.data);
        updateEntry(entry);
      } else if (event.data?.persistent) {
        syncActiveRegistry(event.data);
      }
      return;
    }
    if (!run.persistent && !entry) return;
    if (event.type === "persistent.state" || event.type === "persistent.evaluation" || event.type === "persistent.steered") {
      if (run) run.persistent = event.data;
      if (entry) {
        entry.run.persistent = event.data;
        // Clear live draft once backend commits a new feed item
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
    syncLiveComposer,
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
