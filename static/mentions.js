/* @-Mention autocomplete (@file, @folder, @linked, @chat) and mention chips tray. */
"use strict";
(() => {
  const MAX_MENTIONS = 16;
  const $ = (id) => document.getElementById(id);
  const api = window.GPTAgent?.api;
  const KIND_LABELS = { file: "파일", folder: "폴더", linked: "연결 폴더", chat: "대화" };

  const drafts = new Map(); // chatKey -> array of { kind, ref, label, project_id? }
  let activeChatId = null;
  let activeKind = null; // null = all
  let items = [];
  let activeIndex = 0;
  let triggerRange = null; // { start, end, query }
  let fetchTicket = 0;
  let onChangeCb = null;

  const palette = document.createElement("div");
  palette.id = "mention-palette";
  palette.className = "mention-palette";
  palette.hidden = true;
  palette.setAttribute("role", "dialog");
  palette.setAttribute("aria-label", "@ 컨텍스트 멘션");

  const filterBar = document.createElement("div");
  filterBar.className = "mention-filters";
  const filterDefs = [
    [null, "전체"],
    ["file", "파일"],
    ["folder", "폴더"],
    ["linked", "연결 폴더"],
    ["chat", "대화"],
  ];
  const filterBtns = filterDefs.map(([kind, label]) => {
    const btn = document.createElement("button");
    btn.type = "button";
    btn.className = "mention-filter-btn";
    btn.textContent = label;
    btn.setAttribute("aria-pressed", String(kind === null));
    btn.addEventListener("mousedown", (e) => e.preventDefault());
    btn.addEventListener("click", () => {
      activeKind = kind;
      for (const [k, b] of filterBtns) b.setAttribute("aria-pressed", String(k === activeKind));
      if (triggerRange) fetchOptions(triggerRange.query);
    });
    filterBar.append(btn);
    return [kind, btn];
  });

  const list = document.createElement("div");
  list.id = "mention-options";
  list.className = "mention-options";
  list.setAttribute("role", "listbox");

  const statusLine = document.createElement("p");
  statusLine.className = "setting-help";
  statusLine.style.margin = "0";
  palette.append(filterBar, statusLine, list);

  function chatKey(id = activeChatId) {
    return id || "new";
  }
  function getDraft(id = activeChatId) {
    return drafts.get(chatKey(id)) || [];
  }
  function setDraft(id, next) {
    const key = chatKey(id);
    if (next.length) drafts.set(key, next);
    else drafts.delete(key);
    renderTray();
    onChangeCb?.();
  }
  function consumeDraft(id = activeChatId) {
    const itemsCopy = [...getDraft(id)];
    drafts.delete(chatKey(id));
    renderTray();
    onChangeCb?.();
    return itemsCopy;
  }
  function clearDraft(id = activeChatId) {
    drafts.delete(chatKey(id));
    renderTray();
    onChangeCb?.();
  }

  function ensureTray() {
    let tray = $("composer-mentions");
    if (!tray) {
      tray = document.createElement("div");
      tray.id = "composer-mentions";
      tray.className = "composer-mentions";
      tray.setAttribute("aria-label", "@참조 컨텍스트");
      tray.hidden = true;
      const anchor = $("composer-attachments") || $("prompt");
      anchor?.before(tray);
    }
    if (!palette.isConnected) $("composer")?.before(palette);
    return tray;
  }

  function makeChip(item, { removable = false, onRemove = null } = {}) {
    const chip = document.createElement("span");
    chip.className = "mention-chip";
    const tag = document.createElement("span");
    tag.className = "mention-kind-tag";
    tag.textContent = "@" + (KIND_LABELS[item.kind] || item.kind);
    const btn = document.createElement("button");
    btn.type = "button";
    btn.className = "mention-chip-btn";
    btn.textContent = item.label || item.ref;
    btn.title = `${tag.textContent} · ${item.ref}`;
    btn.addEventListener("click", () => {
      if (item.kind === "file") {
        const pid = item.project_id || window.GPTWorkspace?.projectId;
        if (pid && window.GPTWorkspace) {
          window.GPTWorkspace.open(true, false);
          window.GPTWorkspace.selectTab("files", false);
          window.GPTFileEditor?.open(pid, item.ref);
        }
      } else if (item.kind === "chat") {
        window.dispatchEvent(new CustomEvent("gpt-open-source", { detail: { chat_id: item.ref } }));
      }
    });
    chip.append(tag, btn);
    if (removable) {
      const del = document.createElement("button");
      del.type = "button";
      del.className = "mention-chip-remove";
      del.textContent = "×";
      del.setAttribute("aria-label", `${item.label} 멘션 제거`);
      del.addEventListener("click", () => onRemove?.());
      chip.append(del);
    }
    return chip;
  }

  function renderTray() {
    const tray = ensureTray();
    const listItems = getDraft();
    tray.replaceChildren();
    tray.hidden = !listItems.length;
    for (const item of listItems) {
      tray.append(makeChip(item, {
        removable: true,
        onRemove: () => {
          setDraft(activeChatId, getDraft().filter((x) => !(x.kind === item.kind && x.ref === item.ref)));
        },
      }));
    }
  }

  function renderSentChips(mentions) {
    const wrap = document.createElement("div");
    wrap.className = "message-mentions";
    for (const item of mentions || []) {
      wrap.append(makeChip(item, { removable: false }));
    }
    return wrap;
  }

  function close() {
    palette.hidden = true;
    triggerRange = null;
  }

  function highlight(scroll = false) {
    [...list.children].forEach((node, idx) => {
      node.setAttribute("aria-selected", String(idx === activeIndex));
    });
    if (scroll) list.children[activeIndex]?.scrollIntoView({ block: "nearest" });
  }

  function addMention(item) {
    const current = getDraft();
    if (current.some((x) => x.kind === item.kind && x.ref === item.ref)) return;
    if (current.length >= MAX_MENTIONS) {
      window.dispatchEvent(new CustomEvent("gpt-toast", { detail: { text: `@멘션은 최대 ${MAX_MENTIONS}개까지 추가할 수 있습니다.` } }));
      return;
    }
    const clean = { kind: item.kind, ref: item.ref, label: item.label || item.ref };
    if (item.project_id) clean.project_id = item.project_id;
    setDraft(activeChatId, [...current, clean]);
  }

  function pick(index) {
    const item = items[index];
    const input = $("prompt");
    if (!item || !input) return;
    addMention(item);
    if (triggerRange) {
      const val = input.value;
      const before = val.slice(0, triggerRange.start);
      const after = val.slice(triggerRange.end);
      input.value = before + after;
      const pos = before.length;
      input.setSelectionRange(pos, pos);
      input.dispatchEvent(new Event("input", { bubbles: true }));
    }
    close();
    input.focus();
  }

  function drawOptions() {
    activeIndex = 0;
    list.replaceChildren();
    for (const [idx, item] of items.entries()) {
      const btn = document.createElement("button");
      btn.type = "button";
      btn.className = "mention-option";
      btn.setAttribute("role", "option");
      btn.tabIndex = -1;
      const main = document.createElement("span");
      main.className = "mention-option-main";
      const tag = document.createElement("span");
      tag.className = "mention-kind-tag";
      tag.textContent = KIND_LABELS[item.kind] || item.kind;
      const lbl = document.createElement("span");
      lbl.className = "mention-option-label";
      lbl.textContent = item.label || item.ref;
      main.append(tag, lbl);
      const detail = document.createElement("span");
      detail.className = "mention-option-detail";
      detail.textContent = item.detail || "";
      btn.append(main, detail);
      btn.addEventListener("mousedown", (e) => e.preventDefault());
      btn.addEventListener("click", () => pick(idx));
      list.append(btn);
    }
    statusLine.textContent = items.length
      ? "@참조 선택 · ↑↓ 이동 · Enter/Tab 삽입 · Esc 닫기"
      : "일치하는 파일·폴더·대화가 없습니다.";
    highlight();
  }

  function browserLinkedCandidates(query) {
    if (activeKind && activeKind !== "linked") return [];
    const lf = window.GPTLinkedFolder?.listCachedFiles?.();
    if (!Array.isArray(lf) || !lf.length) return [];
    const q = (query || "").toLowerCase();
    return lf
      .filter((entry) => entry.type === "file" && (!q || entry.path.toLowerCase().includes(q)))
      .slice(0, 20)
      .map((entry) => ({
        kind: "linked",
        ref: entry.path,
        label: entry.display || entry.path,
        detail: "연결 폴더 (로컬)",
      }));
  }

  async function fetchOptions(query) {
    const ticket = ++fetchTicket;
    statusLine.textContent = "참조 목록 검색 중…";
    const params = new URLSearchParams({ q: query || "" });
    const pid = window.GPTWorkspace?.projectId;
    if (pid) params.set("project_id", pid);
    if (activeChatId) params.set("chat_id", activeChatId);
    if (activeKind) params.set("kind", activeKind);
    try {
      const data = await api("/api/mentions?" + params.toString());
      if (ticket !== fetchTicket) return;
      const serverItems = data.mentions || [];
      const localLinked = browserLinkedCandidates(query);
      const seen = new Set(serverItems.map((x) => `${x.kind}:${x.ref}`));
      items = [...serverItems, ...localLinked.filter((x) => !seen.has(`${x.kind}:${x.ref}`))].slice(0, 40);
      drawOptions();
    } catch (err) {
      if (ticket === fetchTicket) statusLine.textContent = err.message || "검색 실패";
    }
  }

  function inspectInput() {
    const input = $("prompt");
    if (!input || input.readOnly || document.activeElement !== input) {
      close();
      return;
    }
    const pos = input.selectionStart;
    if (pos == null || pos !== input.selectionEnd) {
      close();
      return;
    }
    const upToCaret = input.value.slice(0, pos);
    const match = upToCaret.match(/(?:^|\s)@([^\s@]*)$/);
    if (!match) {
      close();
      return;
    }
    const query = match[1];
    const start = pos - query.length - 1;
    triggerRange = { start, end: pos, query };
    ensureTray();
    palette.hidden = false;
    fetchOptions(query);
  }

  function attach() {
    const input = $("prompt");
    if (!input) return;
    ensureTray();
    input.addEventListener("input", inspectInput);
    input.addEventListener("click", inspectInput);
    input.addEventListener("blur", () => setTimeout(() => {
      if (!palette.contains(document.activeElement)) close();
    }, 120));
    input.addEventListener("keydown", (event) => {
      if (palette.hidden || event.isComposing) return;
      if (!["ArrowDown", "ArrowUp", "Enter", "Tab", "Escape"].includes(event.key) || event.shiftKey) return;
      event.preventDefault();
      event.stopImmediatePropagation();
      if (event.key === "Escape") { close(); return; }
      if (!items.length) return;
      if (event.key === "Enter" || event.key === "Tab") pick(activeIndex);
      else {
        activeIndex = (activeIndex + (event.key === "ArrowDown" ? 1 : -1) + items.length) % items.length;
        highlight(true);
      }
    }, true);
  }

  window.GPTMentions = {
    getDraft,
    consumeDraft,
    clearDraft,
    renderSentChips,
    addMention,
    setActiveChat(id) {
      activeChatId = id || null;
      renderTray();
    },
    onChange(cb) { onChangeCb = cb; },
  };

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", attach);
  } else {
    attach();
  }
})();
