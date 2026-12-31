/* On-demand V100 local model loader bar & composer readiness lock. */
"use strict";
(() => {
  const $ = (id) => document.getElementById(id);
  const agent = window.GPTAgent;
  const composerArea = document.querySelector(".composer-area");
  const composerForm = $("composer");
  if (!composerArea || !composerForm || !agent) return;

  const bar = document.createElement("div");
  bar.id = "local-model-bar";
  bar.className = "local-model-bar";
  bar.setAttribute("role", "status");
  bar.setAttribute("aria-live", "polite");
  bar.hidden = true;
  bar.innerHTML = `
    <div class="local-model-bar-main">
      <span id="local-model-dot" class="local-model-dot" aria-hidden="true"></span>
      <div class="local-model-bar-copy">
        <strong id="local-model-title">로컬 모델 확인 중…</strong>
        <small id="local-model-sub"></small>
      </div>
      <div class="local-model-bar-actions">
        <button id="local-model-load-btn" type="button" data-variant="primary" hidden>모델 로드</button>
        <button id="local-model-cancel-btn" type="button" hidden>취소</button>
        <button id="local-model-unload-btn" type="button" hidden>언로드</button>
      </div>
    </div>
    <pre id="local-model-log" class="local-model-log" hidden></pre>
  `;
  composerArea.insertBefore(bar, composerForm);

  let activeModel = "";
  let status = null;
  let checking = false;
  let pollTimer = null;
  let syncTicket = 0;
  let knownOnDemand = false;
  let wasLoading = false;
  const manualHold = new Set(); // Models the user explicitly cancelled or unloaded
  const hooks = [];

  function isLocalModel(model) {
    return typeof model === "string" && model.toLowerCase().startsWith("local/");
  }

  function rawName(model) {
    return isLocalModel(model) ? model.slice(6) : String(model || "");
  }

  function notifyHooks() {
    for (const fn of hooks) {
      try { fn(status); } catch {}
    }
  }

  function stopPolling() {
    if (pollTimer) {
      clearTimeout(pollTimer);
      pollTimer = null;
    }
  }

  function isBlocked() {
    if (!isLocalModel(activeModel)) return false;
    if (status && status.enabled === false) return false;
    if (status) {
      const state = status.state;
      if (state === "loading" || state === "unloading") return true;
      if (status.on_demand_load) return !status.ready;
      return false;
    }
    return checking && knownOnDemand;
  }

  function blockPlaceholder() {
    const raw = rawName(activeModel) || "로컬 모델";
    if (!status && checking) {
      return `V100에서 ${raw} 준비 상태 확인 중…`;
    }
    const st = status?.state;
    if (st === "loading") {
      return `V100에서 ${raw} 로딩 중… 준비가 완료되면 입력창이 자동으로 활성화됩니다.`;
    }
    if (st === "unloading") {
      return `V100에서 ${raw} 언로드 중…`;
    }
    if (st === "error") {
      return `V100 모델(${raw}) 로딩 실패 · 위 [다시 시도]를 누르거나 설정을 확인하세요.`;
    }
    return `V100에 ${raw} 모델이 로드되어 있지 않습니다. 위 [모델 로드]를 눌러 시작하세요.`;
  }

  function renderBar() {
    if (!isLocalModel(activeModel)) {
      bar.hidden = true;
      return;
    }
    const st = status;
    if (!st) {
      if (checking && knownOnDemand) {
        bar.hidden = false;
        bar.dataset.state = "loading";
        $("local-model-title").textContent = `V100 준비 상태 확인 중 · ${rawName(activeModel)}`;
        $("local-model-sub").textContent = "잠시만 기다려 주세요…";
        $("local-model-load-btn").hidden = true;
        $("local-model-cancel-btn").hidden = true;
        $("local-model-unload-btn").hidden = true;
        $("local-model-log").hidden = true;
      } else {
        bar.hidden = true;
      }
      return;
    }

    const activeOnDemand = !!st.on_demand_load || st.state === "loading" || st.state === "unloading";
    if (!st.enabled || !activeOnDemand) {
      bar.hidden = true;
      return;
    }

    bar.hidden = false;
    bar.dataset.state = st.state || "unloaded";
    const raw = rawName(activeModel);
    const loadBtn = $("local-model-load-btn");
    const cancelBtn = $("local-model-cancel-btn");
    const unloadBtn = $("local-model-unload-btn");
    const logEl = $("local-model-log");

    if (st.state === "loading") {
      const sec = Math.max(0, Math.floor(Number(st.elapsed_seconds || 0)));
      const targetRaw = rawName(st.target_model || activeModel);
      $("local-model-title").textContent = `V100 모델 로딩 중 · ${targetRaw}` + (sec > 0 ? ` (${sec}초)` : "");
      $("local-model-sub").textContent = st.message || "V100 서버가 모델을 메모리에 올리고 있습니다. 완료되면 입력창이 자동으로 열립니다.";
      loadBtn.hidden = true;
      cancelBtn.hidden = false;
      cancelBtn.disabled = false;
      unloadBtn.hidden = true;
    } else if (st.state === "unloading") {
      $("local-model-title").textContent = `V100 모델 언로드 중 · ${raw}`;
      $("local-model-sub").textContent = st.message || "VRAM을 해제하는 중입니다…";
      loadBtn.hidden = true;
      cancelBtn.hidden = true;
      unloadBtn.hidden = true;
    } else if (st.state === "ready") {
      $("local-model-title").textContent = `V100 준비 완료 · ${raw}`;
      $("local-model-sub").textContent = "모델이 메모리에 준비되어 바로 프롬프트를 입력할 수 있습니다.";
      loadBtn.hidden = true;
      cancelBtn.hidden = true;
      unloadBtn.hidden = !st.can_unload;
      unloadBtn.disabled = false;
    } else if (st.state === "error") {
      $("local-model-title").textContent = `V100 모델 로딩 실패 · ${raw}`;
      $("local-model-sub").textContent = st.error || st.message || "V100 서버 연결과 로드 명령을 확인하세요.";
      loadBtn.textContent = "다시 시도";
      loadBtn.hidden = !st.can_load;
      loadBtn.disabled = false;
      cancelBtn.hidden = true;
      unloadBtn.hidden = true;
    } else {
      // unloaded
      $("local-model-title").textContent = `V100 모델 대기 중 · ${raw}`;
      $("local-model-sub").textContent = st.can_load
        ? (st.message || "모델을 로딩하면 프롬프트 입력창이 활성화됩니다.")
        : "설정 → 공급자 키 → 로컬 AI 서버에서 SSH 명령 또는 HTTP 제어 URL을 입력하세요.";
      loadBtn.textContent = "모델 로드";
      loadBtn.hidden = !st.can_load;
      loadBtn.disabled = false;
      cancelBtn.hidden = true;
      unloadBtn.hidden = true;
    }

    const tail = (st.log_tail || "").trim();
    if (tail && (st.state === "loading" || st.state === "error")) {
      logEl.textContent = tail;
      logEl.hidden = false;
    } else {
      logEl.textContent = "";
      logEl.hidden = true;
    }
  }

  function applyStatus(nextStatus, { fromPoll = false } = {}) {
    const prevWasLoading = wasLoading || status?.state === "loading";
    status = nextStatus;
    knownOnDemand = !!nextStatus?.on_demand_load;
    wasLoading = nextStatus?.state === "loading";
    checking = false;
    renderBar();
    notifyHooks();

    if (nextStatus?.state === "loading" || nextStatus?.state === "unloading") {
      schedulePoll();
    } else {
      stopPolling();
    }

    if (prevWasLoading && nextStatus?.state === "ready" && nextStatus?.ready) {
      manualHold.delete(activeModel.toLowerCase());
      window.dispatchEvent(new CustomEvent("gpt-local-model-ready", { detail: { model: activeModel, status: nextStatus } }));
      // Focus the newly unlocked composer if no modal dialog is open
      const anyDialogOpen = [...document.querySelectorAll("dialog")].some((d) => d.open);
      const promptEl = $("prompt");
      if (!anyDialogOpen && promptEl && !promptEl.disabled) {
        requestAnimationFrame(() => promptEl.focus({ preventScroll: true }));
      }
      if (fromPoll) {
        const toast = $("toast");
        if (toast) {
          toast.textContent = `V100 모델 준비 완료 · ${rawName(activeModel)}`;
          toast.hidden = false;
          clearTimeout(toast._localTimer);
          toast._localTimer = setTimeout(() => { toast.hidden = true; }, 2800);
        }
      }
    }
  }

  function schedulePoll() {
    stopPolling();
    if (!isLocalModel(activeModel)) return;
    const polledModel = activeModel;
    pollTimer = setTimeout(async () => {
      if (activeModel !== polledModel) return;
      try {
        const data = await agent.api(`/api/providers/local/status?model=${encodeURIComponent(polledModel)}&probe=1`);
        if (activeModel !== polledModel) return;
        applyStatus(data, { fromPoll: true });
      } catch {
        if (activeModel === polledModel && status?.state === "loading") {
          schedulePoll();
        }
      }
    }, 900);
  }

  async function triggerLoad(model = activeModel, { force = false } = {}) {
    if (!isLocalModel(model)) return null;
    activeModel = model;
    manualHold.delete(model.toLowerCase());
    stopPolling();
    const ticket = ++syncTicket;
    const loadBtn = $("local-model-load-btn");
    if (loadBtn) loadBtn.disabled = true;
    try {
      const data = await agent.api("/api/providers/local/load", { model, force });
      if (ticket !== syncTicket) return data;
      applyStatus(data, { fromPoll: false });
      return data;
    } catch (err) {
      if (ticket !== syncTicket) return null;
      applyStatus({
        ...(status || {}),
        enabled: true,
        on_demand_load: true,
        can_load: true,
        model,
        target_model: model,
        state: "error",
        ready: false,
        error: err.message || "로컬 모델 로딩 신호 전송에 실패했습니다.",
        message: err.message || "로컬 모델 로딩 신호 전송에 실패했습니다.",
      });
      return null;
    }
  }

  async function cancelLoad() {
    if (!isLocalModel(activeModel)) return;
    manualHold.add(activeModel.toLowerCase());
    stopPolling();
    const cancelBtn = $("local-model-cancel-btn");
    if (cancelBtn) cancelBtn.disabled = true;
    try {
      const data = await agent.api("/api/providers/local/cancel", {});
      wasLoading = false;
      applyStatus(data);
    } catch (err) {
      if (cancelBtn) cancelBtn.disabled = false;
    }
  }

  async function unloadModel() {
    if (!isLocalModel(activeModel)) return;
    manualHold.add(activeModel.toLowerCase());
    stopPolling();
    const unloadBtn = $("local-model-unload-btn");
    if (unloadBtn) unloadBtn.disabled = true;
    try {
      const data = await agent.api("/api/providers/local/unload", { model: activeModel });
      wasLoading = false;
      applyStatus(data);
    } catch (err) {
      applyStatus({
        ...(status || {}),
        state: "error",
        ready: false,
        error: err.message || "언로드에 실패했습니다.",
      });
    }
  }

  async function syncModel(model, { autoLoad = false, forceProbe = false, resetHold = false } = {}) {
    const prevModel = activeModel;
    const changed = (model || "").toLowerCase() !== (prevModel || "").toLowerCase();
    activeModel = model || "";

    if (!isLocalModel(activeModel)) {
      stopPolling();
      status = null;
      checking = false;
      wasLoading = false;
      bar.hidden = true;
      notifyHooks();
      return;
    }

    if (changed || resetHold) {
      manualHold.delete(activeModel.toLowerCase());
      if (changed) {
        status = null;
        wasLoading = false;
      }
    } else if (!forceProbe && status && (status.state === "loading" || status.state === "ready" || status.state === "error" || manualHold.has(activeModel.toLowerCase()))) {
      // Already tracking this exact model cleanly
      renderBar();
      notifyHooks();
      return;
    }

    const ticket = ++syncTicket;
    checking = true;
    renderBar();
    notifyHooks();

    try {
      const q = `/api/providers/local/status?model=${encodeURIComponent(activeModel)}&probe=1${forceProbe ? "&force=1" : ""}`;
      const data = await agent.api(q);
      if (ticket !== syncTicket) return;
      applyStatus(data);
      const shouldAutoLoad = autoLoad
        && data.enabled
        && data.on_demand_load
        && data.auto_load_on_select
        && data.can_load
        && !data.ready
        && data.state === "unloaded"
        && !manualHold.has(activeModel.toLowerCase());
      if (shouldAutoLoad) {
        await triggerLoad(activeModel);
      }
    } catch {
      if (ticket !== syncTicket) return;
      checking = false;
      renderBar();
      notifyHooks();
    }
  }

  $("local-model-load-btn").addEventListener("click", () => triggerLoad(activeModel));
  $("local-model-cancel-btn").addEventListener("click", cancelLoad);
  $("local-model-unload-btn").addEventListener("click", unloadModel);

  window.addEventListener("gpt-local-ai-key", () => {
    manualHold.clear();
    if (isLocalModel(activeModel)) {
      syncModel(activeModel, { autoLoad: false, forceProbe: true, resetHold: true });
    }
  });

  window.GPTLocalLoader = {
    syncModel,
    triggerLoad,
    cancelLoad,
    unloadModel,
    isBlocked,
    blockPlaceholder,
    getStatus: () => status,
    isOnDemandEnabled: () => !!status?.on_demand_load || knownOnDemand,
    getLoadedSet: () => new Set((status?.loaded_models || []).map((m) => String(m).toLowerCase())),
    setConfigHint: (localCfg) => {
      if (localCfg && typeof localCfg.on_demand_load === "boolean") {
        knownOnDemand = localCfg.on_demand_load;
      }
    },
    registerControlsHook: (fn) => {
      if (typeof fn === "function") hooks.push(fn);
    },
  };
})();
