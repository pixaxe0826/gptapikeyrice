/* Live context window occupancy meter & manual /compact controller. */
"use strict";
(() => {
  const api = window.GPTAgent?.api;
  const $ = (id) => document.getElementById(id);
  let activeChatId = null;
  let currentModel = null;
  let snapshot = null;
  let compacting = false;
  let fetchTicket = 0;

  function fmtTokens(n) {
    n = Number(n) || 0;
    if (n >= 1_000_000) return (n / 1_000_000).toFixed(2).replace(/\.00$/, "") + "M";
    if (n >= 1_000) return (n / 1_000).toFixed(n >= 100_000 ? 0 : 1).replace(/\.0$/, "") + "K";
    return String(n);
  }

  function mount() {
    const tools = document.querySelector(".composer-tools");
    if (!tools || $("context-meter-btn")) return;

    const wrap = document.createElement("div");
    wrap.className = "ctx-meter-wrap";
    wrap.innerHTML = `
      <button id="context-meter-btn" class="ctx-meter-btn" type="button" data-status="ok"
        aria-haspopup="dialog" aria-expanded="false" title="컨텍스트 윈도우 사용량 및 수동 압축(/compact)">
        <span class="ctx-meter-bar" aria-hidden="true"><span id="context-meter-fill" class="ctx-meter-fill"></span></span>
        <span id="context-meter-label">0%</span>
      </button>
      <div id="context-popover" class="ctx-popover" role="dialog" aria-label="컨텍스트 문맥 관리" hidden>
        <div class="ctx-popover-head">
          <strong>컨텍스트 윈도우</strong>
          <button id="context-popover-close" type="button" class="icon-button" aria-label="닫기">×</button>
        </div>
        <div class="ctx-stats-grid">
          <div class="ctx-stat"><span>현재 사용량</span><strong id="ctx-used-val">—</strong></div>
          <div class="ctx-stat"><span>자동 압축 기준</span><strong id="ctx-limit-val">—</strong></div>
          <div class="ctx-stat"><span>모델 전체 창</span><strong id="ctx-window-val">—</strong></div>
          <div class="ctx-stat"><span>측정 방식</span><strong id="ctx-mode-val">추정</strong></div>
        </div>
        <p id="ctx-last-compaction" class="ctx-last-note" hidden></p>
        <form id="ctx-compact-form" class="ctx-compact-form">
          <input id="ctx-compact-focus" type="text" maxlength="2000"
            placeholder="보존 포커스 (선택): 예) API 스펙과 수정된 파일 경로 유지">
          <div class="ctx-compact-actions">
            <small class="setting-help">채팅창에 <code>/compact</code> 입력도 가능</small>
            <button id="ctx-compact-run" type="submit" class="primary-button">지금 압축</button>
          </div>
          <p id="ctx-compact-status" class="setting-status" role="status"></p>
        </form>
      </div>
    `;
    const subagents = tools.querySelector(".worker-chat-toggle");
    if (subagents) subagents.before(wrap);
    else tools.append(wrap);

    const btn = $("context-meter-btn");
    const pop = $("context-popover");
    const close = () => {
      pop.hidden = true;
      btn.setAttribute("aria-expanded", "false");
    };
    btn.addEventListener("click", (e) => {
      e.stopPropagation();
      const willOpen = pop.hidden;
      pop.hidden = !willOpen;
      btn.setAttribute("aria-expanded", String(willOpen));
      if (willOpen) {
        refresh();
        $("ctx-compact-focus")?.focus();
      }
    });
    $("context-popover-close").addEventListener("click", close);
    document.addEventListener("click", (e) => {
      if (!pop.hidden && !wrap.contains(e.target)) close();
    });
    document.addEventListener("keydown", (e) => {
      if (e.key === "Escape" && !pop.hidden) close();
    });
    $("ctx-compact-form").addEventListener("submit", async (e) => {
      e.preventDefault();
      await runCompact($("ctx-compact-focus").value.trim());
    });
  }

  function render() {
    mount();
    const btn = $("context-meter-btn");
    if (!btn) return;
    if (!snapshot) {
      $("context-meter-label").textContent = "—";
      $("context-meter-fill").style.width = "0%";
      btn.dataset.status = "ok";
      return;
    }
    const pct = Math.max(0, Math.min(100, Number(snapshot.percent) || 0));
    btn.dataset.status = snapshot.status || "ok";
    $("context-meter-fill").style.width = pct + "%";
    $("context-meter-label").textContent = `${Math.round(pct)}% · ${fmtTokens(snapshot.used_tokens)}/${fmtTokens(snapshot.limit_tokens)}`;
    btn.title = `컨텍스트 ${pct.toFixed(1)}% (${(snapshot.used_tokens || 0).toLocaleString()} / ${(snapshot.limit_tokens || 0).toLocaleString()} 토큰 · 클릭하여 수동 압축)`;

    $("ctx-used-val").textContent = `${(snapshot.used_tokens || 0).toLocaleString()} (${pct.toFixed(1)}%)`;
    $("ctx-limit-val").textContent = `${(snapshot.limit_tokens || 0).toLocaleString()} 토큰`;
    $("ctx-window-val").textContent = `${(snapshot.window_tokens || 0).toLocaleString()} 토큰`;
    $("ctx-mode-val").textContent = snapshot.measured ? "API 실측" : "추정치";

    const last = $("ctx-last-compaction");
    if (snapshot.compaction) {
      const c = snapshot.compaction;
      const saved = Math.max(0, (c.before_tokens || 0) - (c.after_tokens || 0));
      last.textContent = `마지막 압축: ${fmtTokens(c.before_tokens)} → ${fmtTokens(c.after_tokens)} (${fmtTokens(saved)} 절감)`
        + (c.focus ? ` · 포커스: ${c.focus}` : "");
      last.hidden = false;
    } else {
      last.hidden = true;
    }

    const runBtn = $("ctx-compact-run");
    if (runBtn) {
      runBtn.disabled = compacting || !activeChatId || snapshot.can_compact === false;
      runBtn.textContent = compacting ? "압축 중…" : "지금 압축";
    }
  }

  async function refresh(modelOverride) {
    if (!api) return;
    if (modelOverride) currentModel = modelOverride;
    const ticket = ++fetchTicket;
    const params = new URLSearchParams();
    if (activeChatId) params.set("chat_id", activeChatId);
    const badgeModel = $("model-badge")?.textContent?.trim();
    const m = currentModel || badgeModel;
    if (m) params.set("model", m);
    try {
      const data = await api("/api/chats/context?" + params.toString());
      if (ticket !== fetchTicket) return;
      snapshot = data;
      render();
    } catch {
      /* Non-fatal telemetry read. */
    }
  }

  async function runCompact(focus = "") {
    if (!activeChatId) {
      window.GPTNotify?.("압축할 대화가 없습니다.") || alert("압축할 대화가 없습니다.");
      return null;
    }
    if (compacting) return null;
    compacting = true;
    const statusEl = $("ctx-compact-status");
    if (statusEl) { statusEl.textContent = "대화 문맥을 요약·압축하고 있습니다…"; statusEl.dataset.error = "false"; }
    render();
    try {
      const result = await api("/api/chats/compact", { chat_id: activeChatId, focus });
      snapshot = result.context;
      const c = result.compaction;
      const msg = `문맥 압축 완료: ${fmtTokens(c.before_tokens)} → ${fmtTokens(c.after_tokens)} 토큰`;
      if (statusEl) statusEl.textContent = msg;
      if ($("ctx-compact-focus")) $("ctx-compact-focus").value = "";
      render();
      window.dispatchEvent(new CustomEvent("gpt-toast", { detail: { text: msg } }));
      return result;
    } catch (error) {
      if (statusEl) { statusEl.textContent = error.message || "압축에 실패했습니다."; statusEl.dataset.error = "true"; }
      window.dispatchEvent(new CustomEvent("gpt-toast", { detail: { text: error.message || "압축에 실패했습니다." } }));
      return null;
    } finally {
      compacting = false;
      render();
    }
  }

  function handleSlashCommand(rawText) {
    const match = (rawText || "").trim().match(/^\/compact(?:\s+([\s\S]+))?$/i);
    if (!match) return false;
    const focus = (match[1] || "").trim();
    runCompact(focus);
    return true;
  }

  window.GPTContextMeter = {
    refresh,
    compact: runCompact,
    handleSlashCommand,
    get snapshot() { return snapshot; },
  };

  window.addEventListener("gpt-agent-chat", (e) => {
    activeChatId = e.detail.chatId;
    refresh();
  });
  window.addEventListener("gpt-conversation-rendered", () => {
    mount();
    refresh();
  });
  window.addEventListener("gpt-agent-event", (e) => {
    const { run, event } = e.detail;
    if (run.chat_id !== activeChatId) return;
    if (event.type === "context.usage" && event.data) {
      snapshot = { ...(snapshot || {}), ...event.data, chat_id: activeChatId, can_compact: false };
      render();
    } else if (event.type === "context.compacted" || event.type === "settled") {
      refresh();
    }
  });
  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", () => { mount(); refresh(); });
  } else {
    mount();
    refresh();
  }
})();
