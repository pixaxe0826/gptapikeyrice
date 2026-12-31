/* Unified Conversation + File Checkpoint /rewind (time-machine restore) dialog. */
"use strict";
(() => {
  const api = window.GPTAgent?.api;
  let activeChatId = null;
  let selectedMessageId = null;
  let timelineData = null;
  let previewData = null;
  let onAppliedCb = null;

  const dialog = document.createElement("dialog");
  dialog.id = "rewind-dialog";
  dialog.className = "settings-dialog settings-surface rewind-dialog";
  dialog.setAttribute("aria-labelledby", "rewind-title");
  dialog.innerHTML = `
    <div class="dialog-heading">
      <h2 id="rewind-title">타임머신 되돌리기 (/rewind)</h2>
      <button type="button" id="rewind-close" class="icon-button" aria-label="닫기">×</button>
    </div>
    <p class="field-hint">특정 턴을 선택해 대화 기록과 파일 변경을 한 번에 또는 선택적으로 되돌립니다.</p>
    <div class="rewind-layout">
      <div>
        <strong class="field-label">대화 타임라인</strong>
        <div id="rewind-timeline" class="rewind-timeline" role="list"></div>
      </div>
      <div id="rewind-preview" class="rewind-preview-pane">
        <p class="setting-help">왼쪽에서 되돌릴 기준 메시지를 선택하세요.</p>
      </div>
    </div>
    <p id="rewind-status" class="setting-status" role="status"></p>
  `;

  function ensureMounted() {
    if (!dialog.isConnected) {
      document.body.append(dialog);
      dialog.querySelector("#rewind-close").addEventListener("click", () => dialog.close());
    }
  }

  function renderTimeline() {
    const list = dialog.querySelector("#rewind-timeline");
    list.replaceChildren();
    const turns = timelineData?.turns || [];
    if (!turns.length) {
      const p = document.createElement("p");
      p.className = "setting-help";
      p.textContent = "되돌릴 메시지가 없습니다.";
      list.append(p);
      return;
    }
    for (const turn of turns) {
      const btn = document.createElement("button");
      btn.type = "button";
      btn.className = "rewind-turn-btn";
      btn.setAttribute("aria-current", String(turn.message_id === selectedMessageId));

      const meta = document.createElement("div");
      meta.className = "rewind-turn-meta";
      const who = document.createElement("span");
      who.textContent = `#${turn.index + 1} · ${turn.role === "user" ? "나" : "어시스턴트"}`;
      meta.append(who);
      if (turn.file_count > 0) {
        const badge = document.createElement("span");
        badge.className = "setting-badge";
        badge.textContent = `파일 ${turn.file_count}개`;
        meta.append(badge);
      } else if (turn.restored) {
        const badge = document.createElement("span");
        badge.className = "setting-badge";
        badge.textContent = "복원됨";
        meta.append(badge);
      }
      const excerpt = document.createElement("span");
      excerpt.className = "rewind-turn-excerpt";
      excerpt.textContent = turn.excerpt || "(빈 메시지)";
      btn.append(meta, excerpt);
      btn.addEventListener("click", () => loadPreview(turn.message_id));
      list.append(btn);
    }
  }

  function renderPreview() {
    const pane = dialog.querySelector("#rewind-preview");
    pane.replaceChildren();
    if (!previewData) {
      pane.innerHTML = `<p class="setting-help">왼쪽에서 되돌릴 기준 메시지를 선택하세요.</p>`;
      return;
    }
    const p = previewData;
    const summary = document.createElement("p");
    summary.className = "setting-help";
    summary.style.margin = "0";
    summary.textContent = `이 시점까지 메시지 ${p.kept_count}개를 유지하고 이후 ${p.removed_count}개 메시지를 제거합니다.`
      + (p.has_files ? ` 영향받는 파일: ${p.files.length}개` : " 이후 파일 변경 없음.");
    pane.append(summary);

    const modes = document.createElement("div");
    modes.className = "rewind-modes";
    const defaultMode = p.can_restore_files && p.removed_count > 0
      ? "both"
      : p.can_restore_files ? "code_only" : "chat_only";

    const options = [
      {
        value: "both",
        label: "대화 + 파일 모두 되돌리기",
        desc: "선택한 시점 이후의 대화와 파일 변경을 한 번에 되돌립니다.",
        disabled: !p.can_restore_files && p.has_files,
      },
      {
        value: "code_only",
        label: "파일만 되돌리기",
        desc: "대화 기록은 그대로 두고 파일 변경만 복원합니다.",
        disabled: !p.can_restore_files,
      },
      {
        value: "chat_only",
        label: "대화만 되돌리기",
        desc: "디스크 파일은 건드리지 않고 대화 기록만 이 시점으로 되감습니다.",
        disabled: p.removed_count === 0,
      },
    ];
    let chosenMode = options.find((o) => o.value === defaultMode && !o.disabled)?.value
      || options.find((o) => !o.disabled)?.value
      || "chat_only";

    for (const opt of options) {
      const label = document.createElement("label");
      label.className = "rewind-mode-option";
      const radio = document.createElement("input");
      radio.type = "radio";
      radio.name = "rewind-mode";
      radio.value = opt.value;
      radio.checked = opt.value === chosenMode;
      radio.disabled = opt.disabled;
      radio.addEventListener("change", () => { chosenMode = opt.value; });
      const text = document.createElement("span");
      text.innerHTML = `<strong>${opt.label}</strong><small>${opt.desc}</small>`;
      label.append(radio, text);
      modes.append(label);
    }
    pane.append(modes);

    if (p.files?.length) {
      for (const f of p.files) {
        const heading = document.createElement("strong");
        heading.style.fontSize = "12.5px";
        heading.textContent = `${f.path} (${f.action === "delete" ? "생성 취소·삭제" : "복원"})` + (f.conflict ? " · 외부 변경 충돌" : "");
        const pre = document.createElement("pre");
        pre.className = "agent-log";
        pre.style.maxHeight = "140px";
        pre.textContent = f.diff || "(변경 내용)";
        pane.append(heading, pre);
      }
    }

    const actions = document.createElement("div");
    actions.className = "setting-actions";
    const applyBtn = document.createElement("button");
    applyBtn.type = "button";
    applyBtn.className = "primary-button";
    applyBtn.textContent = "되돌리기 실행";
    applyBtn.disabled = p.removed_count === 0 && !p.can_restore_files;
    applyBtn.addEventListener("click", async () => {
      const statusEl = dialog.querySelector("#rewind-status");
      applyBtn.disabled = true;
      statusEl.textContent = "되돌리는 중…";
      statusEl.dataset.error = "false";
      try {
        const res = await api("/api/rewind", {
          chat_id: activeChatId,
          message_id: selectedMessageId,
          mode: chosenMode,
          revision: p.revision,
          preview_token: p.preview_token,
        });
        dialog.close();
        const parts = [];
        if (res.removed_messages > 0) parts.push(`메시지 ${res.removed_messages}개 되감기`);
        if (res.restored_files?.length) parts.push(`파일 ${res.restored_files.length}개 복원`);
        window.dispatchEvent(new CustomEvent("gpt-toast", { detail: { text: "되돌리기 완료: " + (parts.join(" · ") || "적용됨") } }));
        onAppliedCb?.(res);
        window.GPTWorkspace?.refresh?.();
      } catch (err) {
        statusEl.textContent = err.message || "되돌리기에 실패했습니다.";
        statusEl.dataset.error = "true";
        applyBtn.disabled = false;
      }
    });
    actions.append(applyBtn);
    pane.append(actions);
  }

  async function loadPreview(messageId) {
    selectedMessageId = messageId;
    renderTimeline();
    const pane = dialog.querySelector("#rewind-preview");
    pane.innerHTML = `<p class="setting-help">미리보기를 불러오는 중…</p>`;
    try {
      previewData = await api(
        "/api/rewind/preview?chat_id=" + encodeURIComponent(activeChatId)
        + "&message_id=" + encodeURIComponent(messageId),
      );
      renderPreview();
    } catch (err) {
      const errP = document.createElement("p");
      errP.className = "setting-help";
      errP.textContent = err.message || "미리보기를 불러오지 못했습니다.";
      pane.replaceChildren(errP);
    }
  }

  async function open(chatId = activeChatId, messageId = null) {
    if (!chatId) {
      window.dispatchEvent(new CustomEvent("gpt-toast", { detail: { text: "되돌릴 대화가 없습니다." } }));
      return;
    }
    ensureMounted();
    activeChatId = chatId;
    selectedMessageId = messageId;
    previewData = null;
    dialog.querySelector("#rewind-status").textContent = "";
    dialog.querySelector("#rewind-timeline").innerHTML = `<p class="setting-help">불러오는 중…</p>`;
    dialog.querySelector("#rewind-preview").innerHTML = `<p class="setting-help">왼쪽에서 기준 메시지를 선택하세요.</p>`;
    if (!dialog.open) dialog.showModal();
    try {
      timelineData = await api("/api/rewind/timeline?chat_id=" + encodeURIComponent(chatId));
      if (!selectedMessageId && timelineData.turns?.length) {
        const defaultIdx = Math.max(0, timelineData.turns.length - 2);
        selectedMessageId = timelineData.turns[defaultIdx].message_id;
      }
      renderTimeline();
      if (selectedMessageId) await loadPreview(selectedMessageId);
    } catch (err) {
      dialog.querySelector("#rewind-status").textContent = err.message || "타임라인을 불러오지 못했습니다.";
    }
  }

  function handleSlashCommand(rawText) {
    if (!/^\/rewind\s*$/i.test((rawText || "").trim())) return false;
    open(activeChatId);
    return true;
  }

  window.GPTRewind = {
    open,
    handleSlashCommand,
    setActiveChat(id) { activeChatId = id || null; },
    onApplied(cb) { onAppliedCb = cb; },
  };
})();
