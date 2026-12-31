/* Codex & Claude inspired Reply and Inline Annotation controller. */
"use strict";
(() => {
  const MAX_ITEMS = 20;
  const MAX_QUOTE = 4000;
  const MAX_COMMENT = 4000;
  const ANCHOR_CTX = 60;
  const $ = (id) => document.getElementById(id);

  // Draft annotations keyed by chatId ("new" when no chat is active).
  const drafts = new Map();
  let activeChatId = null;
  let activeChatRef = null;
  let onChangeCb = null;
  let onQuickSendCb = null;
  let currentSelection = null; // { messageId, quote, prefix, suffix, rect }
  let editingDraftId = null;
  let selectionTimer = null;

  // 1. Floating Selection Toolbar (↳ 답글 | 💬 주석 달기)
  const selBar = document.createElement("div");
  selBar.id = "ann-selection-bar";
  selBar.className = "ann-selection-bar";
  selBar.hidden = true;
  selBar.setAttribute("role", "toolbar");
  selBar.setAttribute("aria-label", "선택한 텍스트 답글 및 주석");
  const btnReply = document.createElement("button");
  btnReply.type = "button";
  btnReply.className = "ann-selection-btn";
  btnReply.id = "ann-btn-reply";
  btnReply.textContent = "↳ 답글";
  btnReply.title = "선택한 부분을 인용해 답글 달기";
  const sep = document.createElement("span");
  sep.className = "ann-selection-sep";
  sep.setAttribute("aria-hidden", "true");
  const btnComment = document.createElement("button");
  btnComment.type = "button";
  btnComment.className = "ann-selection-btn";
  btnComment.id = "ann-btn-comment";
  btnComment.textContent = "💬 주석 달기";
  btnComment.title = "선택한 부분에 지시·주석 달기";
  selBar.append(btnReply, sep, btnComment);
  // Keep browser text selection intact on mousedown so click receives exact range.
  selBar.addEventListener("mousedown", (e) => e.preventDefault());

  // 2. Inline Comment Composer / Viewer Popover
  const popover = document.createElement("div");
  popover.id = "ann-popover";
  popover.className = "ann-popover";
  popover.hidden = true;
  popover.setAttribute("role", "dialog");
  popover.setAttribute("aria-label", "인라인 주석");
  popover.innerHTML = `
    <div class="ann-popover-head">
      <span class="ann-popover-title" id="ann-popover-title">주석 달기</span>
      <button type="button" class="ann-popover-close" id="ann-popover-close" aria-label="닫기">×</button>
    </div>
    <blockquote class="ann-popover-quote" id="ann-popover-quote"></blockquote>
    <textarea class="ann-popover-input" id="ann-popover-input" maxlength="${MAX_COMMENT}" placeholder="이 부분에 대한 지시나 코멘트를 입력하세요… (Enter 추가 · Ctrl+Enter 바로 전송)"></textarea>
    <p class="ann-popover-body" id="ann-popover-body" hidden></p>
    <div class="ann-popover-foot">
      <span class="ann-popover-hint" id="ann-popover-hint">Enter 추가 · Shift+Enter 줄바꿈</span>
      <div class="ann-popover-actions" id="ann-popover-actions"></div>
    </div>
  `;

  function ensureMounted() {
    if (!selBar.isConnected) document.body.append(selBar);
    if (!popover.isConnected) document.body.append(popover);
  }

  function chatKey(id = activeChatId) {
    return id || "new";
  }

  function listFor(id = activeChatId) {
    return drafts.get(chatKey(id)) || [];
  }

  function setListFor(id, items) {
    const key = chatKey(id);
    if (items.length) drafts.set(key, items);
    else drafts.delete(key);
    renderTray();
    syncHighlights();
    onChangeCb?.();
  }

  function notifyChange() {
    renderTray();
    syncHighlights();
    onChangeCb?.();
  }

  function clampPosition(el, rect, preferAbove = true) {
    el.hidden = false;
    const ew = el.offsetWidth || 220;
    const eh = el.offsetHeight || 42;
    const vw = window.innerWidth;
    const vh = window.innerHeight;
    let left = rect.left + (rect.width - ew) / 2;
    left = Math.max(12, Math.min(vw - ew - 12, left));
    let top = preferAbove ? rect.top - eh - 10 : rect.bottom + 10;
    if (preferAbove && top < 12) top = rect.bottom + 10;
    if (!preferAbove && top + eh > vh - 12) top = Math.max(12, rect.top - eh - 10);
    if (top + eh > vh - 12) top = Math.max(12, vh - eh - 12);
    el.style.left = `${Math.round(left)}px`;
    el.style.top = `${Math.round(top)}px`;
  }

  function hideSelectionBar() {
    selBar.hidden = true;
  }

  function closePopover() {
    popover.hidden = true;
    editingDraftId = null;
  }

  function findMessageContainer(node) {
    const el = node?.nodeType === Node.ELEMENT_NODE ? node : node?.parentElement;
    if (!el) return null;
    if (el.closest(".message-actions, .agent-work-progress, .ann-popover, .ann-selection-bar, .code-head, button, .memory-sources")) {
      return null;
    }
    const contentRoot = el.closest(".message.assistant .message-content, .message.assistant .persistent-msg-assistant");
    if (!contentRoot) return null;
    const article = contentRoot.closest(".message.assistant");
    if (!article || !article.dataset.messageId) return null;
    return { article, contentRoot, messageId: article.dataset.messageId };
  }

  function extractAnchorContext(contentRoot, range) {
    let prefix = "";
    let suffix = "";
    try {
      const preRange = document.createRange();
      preRange.selectNodeContents(contentRoot);
      preRange.setEnd(range.startContainer, range.startOffset);
      prefix = preRange.toString().slice(-ANCHOR_CTX);
    } catch {}
    try {
      const postRange = document.createRange();
      postRange.selectNodeContents(contentRoot);
      postRange.setStart(range.endContainer, range.endOffset);
      suffix = postRange.toString().slice(0, ANCHOR_CTX);
    } catch {}
    return { prefix, suffix };
  }

  function inspectSelection() {
    ensureMounted();
    if (!popover.hidden) {
      hideSelectionBar();
      return;
    }
    if (activeChatRef?.archived) {
      hideSelectionBar();
      return;
    }
    const sel = window.getSelection();
    if (!sel || sel.isCollapsed || sel.rangeCount === 0) {
      currentSelection = null;
      hideSelectionBar();
      return;
    }
    const range = sel.getRangeAt(0);
    const startInfo = findMessageContainer(range.startContainer);
    const endInfo = findMessageContainer(range.endContainer);
    if (!startInfo || !endInfo || startInfo.messageId !== endInfo.messageId) {
      currentSelection = null;
      hideSelectionBar();
      return;
    }
    const rawQuote = sel.toString().trim();
    if (!rawQuote) {
      currentSelection = null;
      hideSelectionBar();
      return;
    }
    const rect = range.getBoundingClientRect();
    if (!rect || (rect.width === 0 && rect.height === 0)) {
      currentSelection = null;
      hideSelectionBar();
      return;
    }
    const { prefix, suffix } = extractAnchorContext(startInfo.contentRoot, range);
    currentSelection = {
      messageId: startInfo.messageId,
      quote: rawQuote.slice(0, MAX_QUOTE),
      prefix,
      suffix,
      rect: {
        left: rect.left,
        top: rect.top,
        right: rect.right,
        bottom: rect.bottom,
        width: rect.width,
        height: rect.height,
      },
    };
    clampPosition(selBar, currentSelection.rect, true);
  }

  function addItem(item) {
    const items = [...listFor()];
    if (items.length >= MAX_ITEMS) {
      alert(`답글·주석은 메시주당 최대 ${MAX_ITEMS}개까지 추가할 수 있습니다.`);
      return null;
    }
    const entry = {
      id: item.id || crypto.randomUUID(),
      kind: item.kind === "reply" ? "reply" : "comment",
      message_id: item.message_id,
      quote: (item.quote || "").trim().slice(0, MAX_QUOTE),
      comment: (item.comment || "").trim().slice(0, MAX_COMMENT),
      ...(item.prefix ? { prefix: item.prefix.slice(-ANCHOR_CTX) } : {}),
      ...(item.suffix ? { suffix: item.suffix.slice(0, ANCHOR_CTX) } : {}),
    };
    if (!entry.quote || !entry.message_id) return null;
    items.push(entry);
    setListFor(activeChatId, items);
    return entry;
  }

  function updateItem(id, nextComment) {
    const items = listFor().map((item) =>
      item.id === id ? { ...item, kind: "comment", comment: nextComment.trim().slice(0, MAX_COMMENT) } : item
    );
    setListFor(activeChatId, items);
  }

  function removeItem(id) {
    const items = listFor().filter((item) => item.id !== id);
    setListFor(activeChatId, items);
  }

  function clearDraft(id = activeChatId) {
    setListFor(id, []);
  }

  function addQuickReply({ messageId, quote, prefix = "", suffix = "" }) {
    const cleanQuote = (quote || "").trim().slice(0, MAX_QUOTE);
    if (!cleanQuote || !messageId) return;
    // Deduplicate identical plain reply quote if already staged.
    const existing = listFor();
    const dup = existing.find((it) => it.kind === "reply" && it.message_id === messageId && it.quote === cleanQuote);
    if (!dup) {
      addItem({ kind: "reply", message_id: messageId, quote: cleanQuote, comment: "", prefix, suffix });
    }
    hideSelectionBar();
    closePopover();
    window.getSelection()?.removeAllRanges();
    const prompt = $("prompt");
    if (prompt) {
      prompt.focus();
      prompt.scrollIntoView({ block: "nearest", behavior: "smooth" });
    }
  }

  function openCommentComposer({ messageId, quote, prefix = "", suffix = "", rect, existingItem = null }) {
    ensureMounted();
    hideSelectionBar();
    editingDraftId = existingItem?.id || null;
    const titleEl = $("ann-popover-title");
    const quoteEl = $("ann-popover-quote");
    const inputEl = $("ann-popover-input");
    const bodyEl = $("ann-popover-body");
    const hintEl = $("ann-popover-hint");
    const actionsEl = $("ann-popover-actions");

    titleEl.textContent = existingItem ? "주석 수정" : "주석 달기";
    quoteEl.textContent = existingItem ? existingItem.quote : quote;
    bodyEl.hidden = true;
    inputEl.hidden = false;
    inputEl.value = existingItem ? existingItem.comment || "" : "";
    hintEl.textContent = existingItem ? "Enter 저장 · Esc 닫기" : "Enter 주석 추가 · Ctrl+Enter 바로 전송";

    const commit = (sendImmediately = false) => {
      const commentText = inputEl.value.trim();
      if (!commentText) {
        inputEl.focus();
        return;
      }
      if (editingDraftId) {
        updateItem(editingDraftId, commentText);
        closePopover();
        if (sendImmediately) onQuickSendCb?.();
        return;
      }
      if (sendImmediately && !listFor().length && !($("prompt")?.value || "").trim()) {
        // Quick single-annotation send directly without altering composer draft.
        const one = {
          id: crypto.randomUUID(),
          kind: "comment",
          message_id: messageId,
          quote: quote.trim().slice(0, MAX_QUOTE),
          comment: commentText.slice(0, MAX_COMMENT),
          ...(prefix ? { prefix: prefix.slice(-ANCHOR_CTX) } : {}),
          ...(suffix ? { suffix: suffix.slice(0, ANCHOR_CTX) } : {}),
        };
        closePopover();
        window.getSelection()?.removeAllRanges();
        onQuickSendCb?.([one]);
        return;
      }
      addItem({ kind: "comment", message_id: messageId, quote, comment: commentText, prefix, suffix });
      closePopover();
      window.getSelection()?.removeAllRanges();
      if (sendImmediately) onQuickSendCb?.();
    };

    actionsEl.replaceChildren();
    if (existingItem) {
      const delBtn = document.createElement("button");
      delBtn.type = "button";
      delBtn.className = "ann-btn is-danger";
      delBtn.textContent = "삭제";
      delBtn.onclick = () => {
        removeItem(existingItem.id);
        closePopover();
      };
      actionsEl.append(delBtn);
    }
    const cancelBtn = document.createElement("button");
    cancelBtn.type = "button";
    cancelBtn.className = "ann-btn";
    cancelBtn.textContent = "취소";
    cancelBtn.onclick = closePopover;

    const addBtn = document.createElement("button");
    addBtn.type = "button";
    addBtn.className = "ann-btn is-primary";
    addBtn.id = "ann-popover-save";
    addBtn.textContent = existingItem ? "저장" : "주석 추가";
    addBtn.onclick = () => commit(false);

    actionsEl.append(cancelBtn, addBtn);

    if (!existingItem) {
      const sendNowBtn = document.createElement("button");
      sendNowBtn.type = "button";
      sendNowBtn.className = "ann-btn";
      sendNowBtn.id = "ann-popover-send-now";
      sendNowBtn.textContent = "바로 전송";
      sendNowBtn.title = "이 주석을 즉시 프롬프트로 전송";
      sendNowBtn.onclick = () => commit(true);
      actionsEl.append(sendNowBtn);
    }

    inputEl.onkeydown = (event) => {
      if (event.isComposing || event.keyCode === 229) return;
      if (event.key === "Escape") {
        event.preventDefault();
        closePopover();
      } else if (event.key === "Enter" && !event.shiftKey) {
        event.preventDefault();
        commit(event.ctrlKey || event.metaKey);
      }
    };

    const anchorRect = rect || { left: window.innerWidth / 2 - 180, top: window.innerHeight / 2 - 100, width: 360, height: 24, bottom: window.innerHeight / 2 - 76 };
    clampPosition(popover, anchorRect, false);
    inputEl.focus();
    inputEl.setSelectionRange(inputEl.value.length, inputEl.value.length);
  }

  function openSentViewer(ann, userMessageId, rect) {
    ensureMounted();
    hideSelectionBar();
    editingDraftId = null;
    $("ann-popover-title").textContent = ann.kind === "comment" ? "전송된 주석" : "전송된 인용 답글";
    $("ann-popover-quote").textContent = ann.quote || "";
    $("ann-popover-input").hidden = true;
    const bodyEl = $("ann-popover-body");
    bodyEl.hidden = false;
    bodyEl.textContent = ann.comment || "(인용 답글로 전송됨)";
    $("ann-popover-hint").textContent = "";

    const actionsEl = $("ann-popover-actions");
    actionsEl.replaceChildren();
    if (userMessageId) {
      const jumpBtn = document.createElement("button");
      jumpBtn.type = "button";
      jumpBtn.className = "ann-btn is-primary";
      jumpBtn.textContent = "답글 메시지로 이동 ↗";
      jumpBtn.onclick = () => {
        closePopover();
        jumpToMessage(userMessageId);
      };
      actionsEl.append(jumpBtn);
    }
    const closeBtn = document.createElement("button");
    closeBtn.type = "button";
    closeBtn.className = "ann-btn";
    closeBtn.textContent = "닫기";
    closeBtn.onclick = closePopover;
    actionsEl.append(closeBtn);

    clampPosition(popover, rect, false);
  }

  btnReply.addEventListener("click", () => {
    if (!currentSelection) return;
    addQuickReply(currentSelection);
  });

  btnComment.addEventListener("click", () => {
    if (!currentSelection) return;
    const captured = { ...currentSelection };
    openCommentComposer(captured);
  });

  popover.querySelector("#ann-popover-close").addEventListener("click", closePopover);

  // 3. Composer Tray Rendering (#composer-annotations)
  function renderTray() {
    const tray = $("composer-annotations");
    if (!tray) return;
    const items = listFor();
    if (!items.length) {
      tray.hidden = true;
      tray.replaceChildren();
      return;
    }
    tray.replaceChildren();
    const commentCount = items.filter((i) => i.kind === "comment").length;
    const replyCount = items.length - commentCount;
    if (items.length > 1 || commentCount > 0) {
      const head = document.createElement("div");
      head.className = "composer-ann-head";
      const label = document.createElement("span");
      const parts = [];
      if (replyCount) parts.push(`답글 ${replyCount}`);
      if (commentCount) parts.push(`주석 ${commentCount}`);
      label.innerHTML = `<strong>${parts.join(" · ")}</strong> — 전송 시 프롬프트 지시로 함께 전달됩니다`;
      const clearBtn = document.createElement("button");
      clearBtn.type = "button";
      clearBtn.className = "composer-ann-clear";
      clearBtn.textContent = "모두 비우기";
      clearBtn.onclick = () => clearDraft();
      head.append(label, clearBtn);
      tray.append(head);
    }

    let commentIdx = 0;
    for (const item of items) {
      const row = document.createElement("div");
      row.className = "composer-ann-item";
      row.dataset.annotationId = item.id;

      const pill = document.createElement("span");
      pill.className = "composer-ann-pill" + (item.kind === "comment" ? " is-comment" : "");
      if (item.kind === "comment") {
        commentIdx += 1;
        pill.textContent = `#${commentIdx}`;
      } else {
        pill.textContent = "↳ 답글";
      }

      const bodyBtn = document.createElement("button");
      bodyBtn.type = "button";
      bodyBtn.className = "composer-ann-body";
      bodyBtn.title = "원본 답변 위치로 이동";
      bodyBtn.onclick = () => jumpToAnnotation(item.message_id, item.id);

      const quoteEl = document.createElement("span");
      quoteEl.className = "composer-ann-quote";
      quoteEl.textContent = `"${item.quote.replace(/\s+/g, " ").slice(0, 140)}"`;
      bodyBtn.append(quoteEl);

      if (item.comment) {
        const cEl = document.createElement("span");
        cEl.className = "composer-ann-comment";
        cEl.textContent = item.comment;
        bodyBtn.append(cEl);
      }

      const actions = document.createElement("div");
      actions.className = "composer-ann-actions";
      const editBtn = document.createElement("button");
      editBtn.type = "button";
      editBtn.textContent = item.kind === "comment" ? "편집" : "주석 추가";
      editBtn.onclick = () => {
        const rect = row.getBoundingClientRect();
        openCommentComposer({ existingItem: item, rect });
      };
      const delBtn = document.createElement("button");
      delBtn.type = "button";
      delBtn.setAttribute("aria-label", "삭제");
      delBtn.textContent = "×";
      delBtn.onclick = () => removeItem(item.id);
      actions.append(editBtn, delBtn);

      row.append(pill, bodyBtn, actions);
      tray.append(row);
    }
    tray.hidden = false;
  }

  // 4. Safe Text-Node Range Highlighting Inside Assistant Messages
  function unwrapHighlights(container) {
    for (const badge of [...container.querySelectorAll(".ann-badge")]) badge.remove();
    const marks = [...container.querySelectorAll("mark.ann-mark")];
    if (!marks.length) return;
    const touched = new Set();
    for (const mark of marks) {
      const parent = mark.parentNode;
      if (!parent) continue;
      touched.add(parent);
      while (mark.firstChild) parent.insertBefore(mark.firstChild, mark);
      mark.remove();
    }
    for (const parent of touched) parent.normalize();
  }

  function collectTextNodes(container) {
    const walker = document.createTreeWalker(container, NodeFilter.SHOW_TEXT);
    const nodes = [];
    let node;
    while ((node = walker.nextNode())) {
      if (!node.nodeValue) continue;
      if (node.parentElement?.closest(".katex, button, .code-head, .ann-badge, script, style")) continue;
      nodes.push(node);
    }
    return nodes;
  }

  function buildNormalizedIndex(nodes) {
    const chars = [];
    const map = []; // parallel to chars: { node, offset }
    let prevSpace = false;
    for (const node of nodes) {
      const val = node.nodeValue;
      for (let i = 0; i < val.length; i++) {
        const ch = val[i];
        if (/\s/.test(ch)) {
          if (!prevSpace && chars.length > 0) {
            chars.push(" ");
            map.push({ node, offset: i });
            prevSpace = true;
          }
        } else {
          chars.push(ch);
          map.push({ node, offset: i });
          prevSpace = false;
        }
      }
    }
    if (chars.length && chars[chars.length - 1] === " ") {
      chars.pop();
      map.pop();
    }
    return { text: chars.join(""), map };
  }

  function normStr(s) {
    return (s || "").replace(/\s+/g, " ").trim();
  }

  function findBestOccurrence(normText, needle, prefix, suffix) {
    if (!needle) return -1;
    const candidates = [];
    let pos = 0;
    while (pos <= normText.length - needle.length) {
      const found = normText.indexOf(needle, pos);
      if (found < 0) break;
      candidates.push(found);
      pos = found + 1;
      if (candidates.length >= 25) break;
    }
    if (!candidates.length) return -1;
    if (candidates.length === 1) return candidates[0];
    const nPre = normStr(prefix);
    const nSuf = normStr(suffix);
    let bestIdx = candidates[0];
    let bestScore = -1;
    for (const idx of candidates) {
      let score = 0;
      if (nPre) {
        const before = normText.slice(Math.max(0, idx - nPre.length - 4), idx);
        for (let k = 1; k <= Math.min(before.length, nPre.length); k++) {
          if (before[before.length - k] === nPre[nPre.length - k]) score += 1;
          else break;
        }
      }
      if (nSuf) {
        const after = normText.slice(idx + needle.length, idx + needle.length + nSuf.length + 4);
        for (let k = 0; k < Math.min(after.length, nSuf.length); k++) {
          if (after[k] === nSuf[k]) score += 1;
          else break;
        }
      }
      if (score > bestScore) {
        bestScore = score;
        bestIdx = idx;
      }
    }
    return bestIdx;
  }

  function wrapMatch(nodes, indexData, startIdx, endIdx, meta) {
    const startRef = indexData.map[startIdx];
    const endRef = indexData.map[endIdx - 1];
    if (!startRef || !endRef) return null;

    // Collect slices across participating text nodes in order.
    const slices = [];
    let inside = false;
    for (const node of nodes) {
      if (node === startRef.node) inside = true;
      if (!inside) continue;
      const from = node === startRef.node ? startRef.offset : 0;
      const to = node === endRef.node ? endRef.offset + 1 : node.nodeValue.length;
      if (to > from) slices.push({ node, from, to });
      if (node === endRef.node) break;
    }
    if (!slices.length) return null;

    let lastMark = null;
    for (const slice of slices) {
      let target = slice.node;
      if (!target.parentNode || target.parentElement?.closest("mark.ann-mark")) continue;
      if (slice.to < target.nodeValue.length) target.splitText(slice.to);
      if (slice.from > 0) target = target.splitText(slice.from);
      const mark = document.createElement("mark");
      mark.className = "ann-mark" + (meta.sent ? " is-sent" : " is-draft");
      mark.dataset.annotationId = meta.item.id;
      mark.title = meta.item.comment || (meta.sent ? "전송된 인용 답글" : "인용 답글");
      target.parentNode.insertBefore(mark, target);
      mark.append(target);
      mark.addEventListener("click", (event) => {
        event.stopPropagation();
        const rect = mark.getBoundingClientRect();
        if (meta.sent) {
          openSentViewer(meta.item, meta.userMessageId, rect);
        } else {
          openCommentComposer({ existingItem: meta.item, rect });
        }
      });
      lastMark = mark;
    }
    if (lastMark) {
      const badge = document.createElement("button");
      badge.type = "button";
      badge.className = "ann-badge" + (meta.sent ? " is-sent" : "");
      badge.dataset.annotationId = meta.item.id;
      badge.textContent = meta.badgeText;
      badge.title = meta.item.comment || (meta.sent ? "전송된 주석 보기" : "주석 편집");
      badge.addEventListener("click", (event) => {
        event.stopPropagation();
        const rect = badge.getBoundingClientRect();
        if (meta.sent) openSentViewer(meta.item, meta.userMessageId, rect);
        else openCommentComposer({ existingItem: meta.item, rect });
      });
      lastMark.after(badge);
    }
    return lastMark;
  }

  function syncHighlights() {
    const messagesEl = $("messages");
    if (!messagesEl) return;
    // Gather sent annotations from chat history + active drafts
    const byTargetMsg = new Map();
    const pushTarget = (msgId, entry) => {
      if (!msgId) return;
      const arr = byTargetMsg.get(msgId) || [];
      arr.push(entry);
      byTargetMsg.set(msgId, arr);
    };

    if (activeChatRef?.messages) {
      for (const msg of activeChatRef.messages) {
        if (msg.role !== "user" || !msg.annotations?.length) continue;
        for (const ann of msg.annotations) {
          pushTarget(ann.message_id, {
            item: ann,
            sent: true,
            userMessageId: msg.id,
            badgeText: ann.kind === "comment" ? "💬" : "↳",
          });
        }
      }
    }

    let draftCommentNum = 0;
    for (const ann of listFor()) {
      const badgeText = ann.kind === "comment" ? `#${++draftCommentNum}` : "↳";
      pushTarget(ann.message_id, { item: ann, sent: false, userMessageId: null, badgeText });
    }

    for (const article of messagesEl.querySelectorAll(".message.assistant")) {
      const msgId = article.dataset.messageId;
      const containers = [...article.querySelectorAll(".message-content, .persistent-msg-assistant")];
      if (!containers.length) continue;
      for (const container of containers) unwrapHighlights(container);
      const targets = byTargetMsg.get(msgId);
      if (!targets?.length) continue;
      // Apply drafts first so pending highlights take precedence if overlapping.
      const ordered = [...targets.filter((t) => !t.sent), ...targets.filter((t) => t.sent)];
      for (const meta of ordered) {
        const needle = normStr(meta.item.quote);
        if (!needle) continue;
        for (const container of containers) {
          const nodes = collectTextNodes(container);
          const indexData = buildNormalizedIndex(nodes);
          const idx = findBestOccurrence(indexData.text, needle, meta.item.prefix, meta.item.suffix);
          if (idx >= 0) {
            wrapMatch(nodes, indexData, idx, idx + needle.length, meta);
            break;
          }
        }
      }
    }
  }

  // 5. Jump & Flash Navigation
  function flashElement(el) {
    if (!el) return;
    el.classList.remove("ann-flash");
    void el.offsetWidth;
    el.classList.add("ann-flash");
    setTimeout(() => el.classList.remove("ann-flash"), 1400);
  }

  function jumpToMessage(messageId) {
    if (!messageId) return;
    const article = [...document.querySelectorAll("#messages .message")].find((el) => el.dataset.messageId === messageId);
    if (!article) return;
    article.scrollIntoView({ behavior: "smooth", block: "center" });
    flashElement(article.querySelector(".message-content") || article);
  }

  function jumpToAnnotation(messageId, annotationId) {
    if (annotationId) {
      const mark = document.querySelector(`#messages mark.ann-mark[data-annotation-id="${CSS.escape(annotationId)}"]`);
      if (mark) {
        mark.scrollIntoView({ behavior: "smooth", block: "center" });
        flashElement(mark);
        return;
      }
    }
    jumpToMessage(messageId);
  }

  // 6. Sent User Bubble Card Renderer
  function renderSentCards(annotations) {
    const wrap = document.createElement("div");
    wrap.className = "message-annotations";
    let commentIdx = 0;
    for (const ann of annotations) {
      const card = document.createElement("div");
      card.className = "message-ann-card" + (ann.kind === "comment" ? " is-comment" : "");

      const head = document.createElement("div");
      head.className = "message-ann-card-head";
      const tag = document.createElement("span");
      tag.className = "message-ann-tag";
      if (ann.kind === "comment") {
        commentIdx += 1;
        tag.textContent = `💬 주석 #${commentIdx}`;
      } else {
        tag.textContent = "↳ 인용 답글";
      }
      const jump = document.createElement("button");
      jump.type = "button";
      jump.className = "message-ann-jump";
      jump.textContent = "원본 보기 ↗";
      jump.onclick = () => jumpToAnnotation(ann.message_id, ann.id);
      head.append(tag, jump);

      const quote = document.createElement("blockquote");
      quote.className = "message-ann-quote";
      quote.textContent = ann.quote || "";
      card.append(head, quote);

      if (ann.comment) {
        const comment = document.createElement("p");
        comment.className = "message-ann-comment";
        comment.textContent = ann.comment;
        card.append(comment);
      }
      wrap.append(card);
    }
    return wrap;
  }

  // 7. Plain-text formatter for Live Steer & Tab Follow-up Queue
  function formatForLiveText(promptText, items) {
    const base = (promptText || "").trim();
    if (!items?.length) return base;
    if (items.length === 1 && items[0].kind === "reply" && !items[0].comment) {
      const q = items[0].quote.split("\n").map((l) => "> " + l).join("\n");
      return `[이전 답변 인용 답글]\n${q}${base ? "\n\n" + base : ""}`;
    }
    const lines = ["[이전 답변 인라인 주석·지시]"];
    items.forEach((ann, idx) => {
      lines.push(`${idx + 1}. 인용: "${ann.quote.replace(/\s+/g, " ").slice(0, 300)}"`);
      if (ann.comment) lines.push(`   지시: ${ann.comment}`);
    });
    if (base) {
      lines.push("", base);
    }
    return lines.join("\n");
  }

  // 8. Global Event Wiring
  document.addEventListener("mouseup", (event) => {
    if (selBar.contains(event.target) || popover.contains(event.target)) return;
    clearTimeout(selectionTimer);
    selectionTimer = setTimeout(inspectSelection, 20);
  });

  document.addEventListener("keyup", (event) => {
    if (event.key === "Escape") {
      hideSelectionBar();
      closePopover();
      return;
    }
    if (event.shiftKey && ["ArrowLeft", "ArrowRight", "ArrowUp", "ArrowDown"].includes(event.key)) {
      clearTimeout(selectionTimer);
      selectionTimer = setTimeout(inspectSelection, 30);
    }
  });

  document.addEventListener("mousedown", (event) => {
    if (!selBar.hidden && !selBar.contains(event.target)) {
      hideSelectionBar();
    }
    if (!popover.hidden && !popover.contains(event.target) && !event.target.closest?.("mark.ann-mark, .ann-badge, .composer-ann-actions")) {
      closePopover();
    }
  });

  window.addEventListener("resize", () => {
    hideSelectionBar();
    if (!popover.hidden) closePopover();
  });

  window.addEventListener("gpt-conversation-rendered", () => {
    hideSelectionBar();
    closePopover();
    syncHighlights();
  });

  // Hide floating bar smoothly while scrolling the messages pane
  window.addEventListener("DOMContentLoaded", () => {
    ensureMounted();
    $("scroll-area")?.addEventListener("scroll", () => {
      if (!selBar.hidden) hideSelectionBar();
    }, { passive: true });
  });

  window.GPTAnnotations = {
    configure({ onChange, onQuickSend }) {
      onChangeCb = onChange || null;
      onQuickSendCb = onQuickSend || null;
    },
    setActiveChat(chatId, chatObj) {
      activeChatId = chatId || null;
      activeChatRef = chatObj || null;
      hideSelectionBar();
      closePopover();
      renderTray();
    },
    getDraft(chatId = activeChatId) {
      return [...listFor(chatId)];
    },
    hasActionableDraft(chatId = activeChatId) {
      return listFor(chatId).some((item) => item.kind === "comment" && !!item.comment.trim());
    },
    hasAnyDraft(chatId = activeChatId) {
      return listFor(chatId).length > 0;
    },
    consumeDraft(chatId = activeChatId) {
      const items = [...listFor(chatId)];
      if (items.length) setListFor(chatId, []);
      return items;
    },
    restoreDraft(chatId, items) {
      if (!items?.length) return;
      setListFor(chatId, items);
    },
    clearDraft,
    replyToMessage(message) {
      if (!message?.id) return;
      const clean = (window.GPTEvidenceDisplay?.copy ? window.GPTEvidenceDisplay.copy(message.content || "") : (message.content || ""))
        .replace(/\s+/g, " ")
        .trim();
      const excerpt = clean.slice(0, 260) + (clean.length > 260 ? "…" : "");
      if (!excerpt) return;
      addQuickReply({ messageId: message.id, quote: excerpt });
    },
    addCodeComment({ path, line, quote, comment }) {
      const msgs = activeChatRef?.messages || [];
      const lastAssistant = [...msgs].reverse().find((m) => m.role === "assistant" && m.id);
      const targetMsgId = lastAssistant?.id || crypto.randomUUID();
      const cleanQuote = (quote || `${path || "code"}:L${line || 1}`).trim();
      const cleanComment = (comment || "").trim();
      if (!cleanQuote || !cleanComment) return null;
      const added = addItem({
        kind: "comment",
        message_id: targetMsgId,
        quote: cleanQuote,
        comment: cleanComment,
      });
      if (added) {
        const promptEl = $("prompt");
        promptEl?.focus();
      }
      return added;
    },
    renderSentCards,
    syncHighlights,
    formatForLiveText,
    jumpToMessage,
    jumpToAnnotation,
  };
})();
