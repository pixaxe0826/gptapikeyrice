/* Scheduled Automations (Cron / Routines) UI for Workspace & Settings. */
"use strict";
(() => {
  const api = window.GPTAgent?.api;
  const $ = (id) => document.getElementById(id);
  let state = { automations: [], recent_runs: [], presets: [] };
  let editingId = null;

  function fmtDate(iso) {
    if (!iso) return "—";
    try {
      return new Date(iso).toLocaleString("ko-KR", {
        month: "2-digit", day: "2-digit", hour: "2-digit", minute: "2-digit",
      });
    } catch { return iso; }
  }

  function renderInto(host) {
    if (!host) return;
    host.replaceChildren();

    const editing = editingId ? state.automations.find((a) => a.id === editingId) : null;

    // 1. Create / Edit Form Card
    const formCard = document.createElement("form");
    formCard.className = "setting-card";
    formCard.innerHTML = `
      <div class="setting-heading">
        <h4>${editing ? "자동화 수정" : "새 예약 자동화 (Cron)"}</h4>
        ${editing ? '<button type="button" data-act="cancel-edit">취소</button>' : ""}
      </div>
      <label class="setting-field">
        <span>이름</span>
        <input name="name" required maxlength="120" placeholder="예: 매일 아침 PR·테스트 점검">
      </label>
      <label class="setting-field">
        <span>실행 프롬프트</span>
        <textarea name="prompt" rows="3" required maxlength="40000" placeholder="정기적으로 에이전트에게 실행할 지시사항을 입력하세요…"></textarea>
      </label>
      <div class="setting-field">
        <span>크론 스케줄 (분 시 일 월 요일)</span>
        <input name="cron_expr" required placeholder="0 9 * * *">
        <div class="automation-presets" data-role="presets"></div>
        <label class="setting-field" style="margin-top:6px;">
          <span>시간대</span>
          <select name="timezone"></select>
        </label>
        <ul class="automation-next-list" data-role="next-runs"></ul>
      </div>
      <div class="settings-grid">
        <label class="setting-field">
          <span>모드</span>
          <select name="mode">
            <option value="act">Act · 실행</option>
            <option value="plan">Plan · 계획</option>
          </select>
        </label>
        <label class="setting-field">
          <span>비용 상한 (USD, 선택)</span>
          <input name="max_cost_usd" type="number" step="0.1" min="0.01" max="500" placeholder="예: 2.0">
        </label>
      </div>
      <label class="setting-switch-row">
        <span>Persistent 루프로 실행<small>목표 달성 시까지 자율 평가·반복합니다.</small></span>
        <input name="persistent" type="checkbox" role="switch">
      </label>
      <label class="setting-switch-row">
        <span>자동화 활성화</span>
        <input name="enabled" type="checkbox" role="switch">
      </label>
      <div class="setting-actions">
        <button type="submit" class="primary-button"></button>
      </div>
      <p class="setting-status" data-role="form-status" role="status"></p>
    `;
    formCard.querySelector("input[name='name']").value = editing?.name || "";
    formCard.querySelector("textarea[name='prompt']").value = editing?.prompt || "";
    formCard.querySelector("input[name='cron_expr']").value = editing?.cron_expr || "0 9 * * *";
    const tzSelect = formCard.querySelector("select[name='timezone']");
    const tzOptions = state.timezones?.length ? state.timezones : [
      { id: "Asia/Seoul", label: "Asia/Seoul (한국 · KST)" },
      { id: "UTC", label: "UTC (협정 세계시)" },
      { id: "local", label: "서버 로컬 시간대" },
    ];
    for (const tz of tzOptions) tzSelect.add(new Option(tz.label, tz.id));
    const desiredTz = editing?.timezone || state.default_timezone || "Asia/Seoul";
    if (![...tzSelect.options].some((o) => o.value === desiredTz)) {
      tzSelect.add(new Option(desiredTz, desiredTz));
    }
    tzSelect.value = desiredTz;
    formCard.querySelector("select[name='mode']").value = editing?.mode === "plan" ? "plan" : "act";
    formCard.querySelector("input[name='max_cost_usd']").value = editing?.max_cost_usd ?? "";
    formCard.querySelector("input[name='persistent']").checked = !!editing?.persistent;
    formCard.querySelector("input[name='enabled']").checked = editing ? !!editing.enabled : true;
    formCard.querySelector("button[type='submit']").textContent = editing ? "변경 저장" : "자동화 추가";

    const presetsWrap = formCard.querySelector("[data-role='presets']");
    const cronInput = formCard.querySelector("input[name='cron_expr']");
    const nextList = formCard.querySelector("[data-role='next-runs']");
    const formStatus = formCard.querySelector("[data-role='form-status']");

    async function validateCronPreview() {
      const expr = cronInput.value.trim();
      const tz = tzSelect.value || "Asia/Seoul";
      if (!expr) { nextList.replaceChildren(); return; }
      try {
        const res = await api("/api/automations/validate", { cron_expr: expr, timezone: tz });
        nextList.replaceChildren();
        const liHead = document.createElement("li");
        liHead.textContent = `주기: ${res.summary} (${tz === "Asia/Seoul" ? "KST" : tz}) · 다음 예정: ${(res.next_runs || []).map(fmtDate).join(", ")}`;
        nextList.append(liHead);
      } catch (err) {
        nextList.replaceChildren();
        const liErr = document.createElement("li");
        liErr.textContent = err.message || "크론 형식을 확인하세요.";
        nextList.append(liErr);
      }
    }

    for (const p of state.presets || []) {
      const b = document.createElement("button");
      b.type = "button";
      b.textContent = p.label;
      b.addEventListener("click", () => {
        cronInput.value = p.cron;
        validateCronPreview();
      });
      presetsWrap.append(b);
    }
    cronInput.addEventListener("change", validateCronPreview);
    tzSelect.addEventListener("change", validateCronPreview);
    validateCronPreview();

    formCard.querySelector("[data-act='cancel-edit']")?.addEventListener("click", () => {
      editingId = null;
      renderAll();
    });

    formCard.addEventListener("submit", async (e) => {
      e.preventDefault();
      const fd = new FormData(formCard);
      const rawCost = String(fd.get("max_cost_usd") || "").trim();
      const payload = {
        ...(editingId ? { id: editingId } : {}),
        name: String(fd.get("name") || "").trim(),
        prompt: String(fd.get("prompt") || "").trim(),
        cron_expr: String(fd.get("cron_expr") || "").trim(),
        timezone: String(fd.get("timezone") || state.default_timezone || "Asia/Seoul"),
        mode: String(fd.get("mode") || "act"),
        persistent: formCard.querySelector("input[name='persistent']").checked,
        enabled: formCard.querySelector("input[name='enabled']").checked,
        project_id: window.GPTWorkspace?.projectId || editing?.project_id || null,
        max_cost_usd: rawCost ? Number(rawCost) : null,
      };
      formStatus.textContent = "저장 중…";
      formStatus.dataset.error = "false";
      try {
        await api("/api/automations", payload);
        editingId = null;
        await refresh();
        window.dispatchEvent(new CustomEvent("gpt-toast", { detail: { text: "예약 자동화를 저장했습니다." } }));
      } catch (err) {
        formStatus.textContent = err.message || "저장에 실패했습니다.";
        formStatus.dataset.error = "true";
      }
    });
    host.append(formCard);

    // 2. Active Automations List
    const listWrap = document.createElement("div");
    listWrap.style.display = "flex";
    listWrap.style.flexDirection = "column";
    listWrap.style.gap = "8px";
    listWrap.style.marginTop = "10px";

    if (!state.automations.length) {
      const p = document.createElement("p");
      p.className = "setting-help";
      p.textContent = "등록된 예약 자동화가 없습니다.";
      listWrap.append(p);
    }

    for (const item of state.automations) {
      const card = document.createElement("section");
      card.className = "automation-card";
      card.dataset.automationId = item.id;

      const head = document.createElement("div");
      head.className = "automation-card-head";
      const title = document.createElement("strong");
      title.textContent = item.name;
      const toggle = document.createElement("input");
      toggle.type = "checkbox";
      toggle.role = "switch";
      toggle.checked = !!item.enabled;
      toggle.setAttribute("aria-label", `${item.name} 활성화`);
      toggle.addEventListener("change", async () => {
        try {
          await api(`/api/automations/${encodeURIComponent(item.id)}/toggle`, { enabled: toggle.checked });
          await refresh();
        } catch (err) {
          toggle.checked = !toggle.checked;
          window.dispatchEvent(new CustomEvent("gpt-toast", { detail: { text: err.message } }));
        }
      });
      head.append(title, toggle);

      const badges = document.createElement("div");
      badges.className = "automation-badges";
      const addBadge = (text) => {
        const s = document.createElement("span");
        s.className = "setting-badge";
        s.textContent = text;
        badges.append(s);
      };
      addBadge((item.summary || item.cron_expr) + " · " + (item.timezone === "Asia/Seoul" ? "KST" : (item.timezone || "UTC")));
      addBadge(item.persistent ? "Persistent" : String(item.mode || "act").toUpperCase());
      addBadge(item.next_run_at ? `다음: ${fmtDate(item.next_run_at)}` : "일시 정지");
      if (item.last_status) addBadge(`최근: ${item.last_status}`);

      const excerpt = document.createElement("p");
      excerpt.className = "setting-help";
      excerpt.style.margin = "0";
      excerpt.textContent = item.prompt.length > 140 ? item.prompt.slice(0, 137) + "…" : item.prompt;

      const actions = document.createElement("div");
      actions.className = "setting-actions";

      const runNow = document.createElement("button");
      runNow.type = "button";
      runNow.className = "primary-button";
      runNow.textContent = "지금 실행";
      runNow.addEventListener("click", async () => {
        runNow.disabled = true;
        runNow.textContent = "실행 중…";
        try {
          const res = await api(`/api/automations/${encodeURIComponent(item.id)}/run`, {});
          window.dispatchEvent(new CustomEvent("gpt-toast", { detail: { text: `'${item.name}' 자동화를 시작했습니다.` } }));
          await refresh();
          if (res.chat_id) {
            window.dispatchEvent(new CustomEvent("gpt-open-source", { detail: { chat_id: res.chat_id } }));
          }
        } catch (err) {
          window.dispatchEvent(new CustomEvent("gpt-toast", { detail: { text: err.message || "실행 실패" } }));
          runNow.disabled = false;
          runNow.textContent = "지금 실행";
        }
      });

      const editBtn = document.createElement("button");
      editBtn.type = "button";
      editBtn.textContent = "편집";
      editBtn.addEventListener("click", () => { editingId = item.id; renderAll(); });

      const delBtn = document.createElement("button");
      delBtn.type = "button";
      delBtn.textContent = "삭제";
      delBtn.addEventListener("click", async () => {
        await api(`/api/automations/${encodeURIComponent(item.id)}/delete`, {});
        if (editingId === item.id) editingId = null;
        await refresh();
      });

      actions.append(runNow, editBtn, delBtn);
      if (item.last_chat_id) {
        const openLast = document.createElement("button");
        openLast.type = "button";
        openLast.textContent = "최근 결과 열기";
        openLast.addEventListener("click", () => {
          window.dispatchEvent(new CustomEvent("gpt-open-source", { detail: { chat_id: item.last_chat_id } }));
        });
        actions.append(openLast);
      }

      card.append(head, badges, excerpt, actions);
      listWrap.append(card);
    }
    host.append(listWrap);

    // 3. Recent Runs History
    if (state.recent_runs?.length) {
      const histCard = document.createElement("section");
      histCard.className = "setting-card";
      histCard.style.marginTop = "10px";
      const h4 = document.createElement("h4");
      h4.textContent = "최근 자동화 실행 기록";
      histCard.append(h4);
      const list = document.createElement("div");
      list.style.display = "flex";
      list.style.flexDirection = "column";
      list.style.gap = "5px";
      for (const r of state.recent_runs.slice(0, 12)) {
        const auto = state.automations.find((a) => a.id === r.automation_id);
        const row = document.createElement("div");
        row.className = "automation-run-row";
        const info = document.createElement("span");
        info.textContent = `${auto?.name || "자동화"} · ${r.status} · ${fmtDate(r.started_at)}`;
        row.append(info);
        if (r.chat_id) {
          const openBtn = document.createElement("button");
          openBtn.type = "button";
          openBtn.textContent = "대화 열기";
          openBtn.addEventListener("click", () => {
            window.dispatchEvent(new CustomEvent("gpt-open-source", { detail: { chat_id: r.chat_id } }));
          });
          row.append(openBtn);
        }
        list.append(row);
      }
      histCard.append(list);
      host.append(histCard);
    }
  }

  function renderAll() {
    renderInto($("agent-automations"));
  }

  async function refresh() {
    if (!api) return;
    try {
      state = await api("/api/automations");
      renderAll();
    } catch { /* Non-fatal */ }
  }

  function openPanel() {
    if (window.GPTWorkspace) {
      window.GPTWorkspace.open(true, false);
      window.GPTWorkspace.selectTab("automations");
    }
  }

  function handleSlashCommand(rawText) {
    if (!/^\/automation\s*$/i.test((rawText || "").trim())) return false;
    openPanel();
    return true;
  }

  window.GPTAutomations = { refresh, openPanel, handleSlashCommand };

  window.addEventListener("gpt-agent-panel-refresh", (e) => {
    if (e.detail.tab === "automations") refresh();
  });
})();
