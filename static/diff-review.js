/* Hunk-by-hunk interactive Diff Review & inline code-review comments. */
"use strict";
(() => {
  const api = window.GPTAgent?.api;
  const $ = (id) => document.getElementById(id);
  let sourceMode = "changes"; // "changes" | "git"
  let activeChangeId = null;
  let activeRunId = null;
  let acceptedHunks = new Set(); // "path:index"
  let reviewContainer = null;

  function ensureUI() {
    const section = $("agent-changes");
    if (!section) return null;
    if (reviewContainer && reviewContainer.isConnected) return reviewContainer;

    const toolbar = document.createElement("div");
    toolbar.className = "diff-review-toolbar";
    toolbar.innerHTML = `
      <div class="diff-source-tabs" role="group" aria-label="Diff 대상 선택">
        <button type="button" data-diff-source="changes" aria-pressed="true">작업 변경</button>
        <button type="button" data-diff-source="git" aria-pressed="false">Git 변경</button>
      </div>
      <div class="setting-actions">
        <button type="button" id="diff-review-refresh">새로고침</button>
      </div>
    `;
    reviewContainer = document.createElement("div");
    reviewContainer.id = "diff-review-files";
    reviewContainer.className = "diff-review-files";

    const legacyList = $("agent-change-list");
    if (legacyList) legacyList.before(toolbar);
    else section.prepend(toolbar);
    const legacyPre = $("agent-diff");
    if (legacyPre) legacyPre.before(reviewContainer);
    else section.append(reviewContainer);

    toolbar.querySelectorAll("[data-diff-source]").forEach((btn) => {
      btn.addEventListener("click", () => {
        sourceMode = btn.dataset.diffSource;
        activeChangeId = null;
        toolbar.querySelectorAll("[data-diff-source]").forEach((b) => {
          b.setAttribute("aria-pressed", String(b.dataset.diffSource === sourceMode));
        });
        loadReview();
      });
    });
    toolbar.querySelector("#diff-review-refresh").addEventListener("click", () => loadReview());
    return reviewContainer;
  }

  function openLineComment(lineEl, file, hunk, lineObj) {
    const existing = lineEl.nextElementSibling;
    if (existing?.classList.contains("diff-inline-comment-box")) {
      existing.remove();
      return;
    }
    const lineNo = lineObj.new_line || lineObj.old_line || hunk.new_start;
    const prefixSign = lineObj.type === "add" ? "+" : lineObj.type === "del" ? "-" : " ";
    const box = document.createElement("div");
    box.className = "diff-inline-comment-box";
    const heading = document.createElement("small");
    heading.className = "setting-help";
    heading.textContent = "코드 리뷰 주석 · ";
    const codeRef = document.createElement("code");
    codeRef.textContent = `${file.path}:${lineNo}`;
    heading.append(codeRef);
    const ta = document.createElement("textarea");
    ta.placeholder = "이 코드 변경에 대한 수정 지시나 리뷰 의견을 입력하세요…";
    const actions = document.createElement("div");
    actions.className = "setting-actions";
    const addBtn = document.createElement("button");
    addBtn.type = "button";
    addBtn.className = "primary-button";
    addBtn.textContent = "프롬프트 주석에 추가";
    const cancelBtn = document.createElement("button");
    cancelBtn.type = "button";
    cancelBtn.textContent = "취소";
    actions.append(addBtn, cancelBtn);
    box.append(heading, ta, actions);
    const addComment = () => {
      const comment = ta.value.trim();
      if (!comment) return;
      const quote = `${file.path}:L${lineNo}\n${prefixSign} ${lineObj.text}`;
      const ok = window.GPTAnnotations?.addCodeComment?.({
        path: file.path,
        line: lineNo,
        quote,
        comment,
      });
      if (ok) {
        box.remove();
        window.dispatchEvent(new CustomEvent("gpt-toast", { detail: { text: `코드 주석 추가됨 (${file.path}:${lineNo})` } }));
      }
    };
    addBtn.addEventListener("click", addComment);
    cancelBtn.addEventListener("click", () => box.remove());
    ta.addEventListener("keydown", (e) => {
      if (e.key === "Enter" && !e.shiftKey && !e.isComposing) {
        e.preventDefault();
        addComment();
      } else if (e.key === "Escape") {
        box.remove();
      }
    });
    lineEl.after(box);
    ta.focus();
  }

  function renderFiles(files) {
    const host = ensureUI();
    if (!host) return;
    host.replaceChildren();
    if (!files || !files.length) {
      const empty = document.createElement("p");
      empty.className = "setting-help";
      empty.textContent = sourceMode === "git"
        ? "현재 스테이징되지 않은 Git Diff가 없습니다."
        : "표시할 Hunk 변경 사항이 없습니다.";
      host.append(empty);
      return;
    }

    for (const file of files) {
      const card = document.createElement("section");
      card.className = "diff-file-card";
      card.dataset.filePath = file.path;

      const head = document.createElement("div");
      head.className = "diff-file-head";
      const pathEl = document.createElement("span");
      pathEl.className = "diff-file-path";
      pathEl.textContent = file.path;
      pathEl.title = file.path;
      const stats = document.createElement("span");
      stats.innerHTML = `<span class="diff-stat-add">+${file.additions}</span> <span class="diff-stat-del">-${file.deletions}</span>`;
      head.append(pathEl, stats);
      card.append(head);

      for (const hunk of file.hunks || []) {
        const hunkKey = `${file.path}:${hunk.index}:${hunk.header}`;
        const hunkEl = document.createElement("div");
        hunkEl.className = "diff-hunk" + (acceptedHunks.has(hunkKey) ? " is-accepted" : "");

        const hHead = document.createElement("div");
        hHead.className = "diff-hunk-head";
        const hText = document.createElement("span");
        hText.textContent = hunk.header;
        const hActions = document.createElement("div");
        hActions.className = "diff-hunk-actions";

        const acceptBtn = document.createElement("button");
        acceptBtn.type = "button";
        acceptBtn.textContent = acceptedHunks.has(hunkKey) ? "✓ 수락됨" : "✓ 수락";
        acceptBtn.addEventListener("click", () => {
          if (acceptedHunks.has(hunkKey)) acceptedHunks.delete(hunkKey);
          else acceptedHunks.add(hunkKey);
          hunkEl.classList.toggle("is-accepted", acceptedHunks.has(hunkKey));
          acceptBtn.textContent = acceptedHunks.has(hunkKey) ? "✓ 수락됨" : "✓ 수락";
        });

        const revertBtn = document.createElement("button");
        revertBtn.type = "button";
        revertBtn.className = "is-danger";
        revertBtn.textContent = "↶ Hunk 되돌리기";
        revertBtn.disabled = !file.can_revert_hunk;
        revertBtn.title = file.can_revert_hunk
          ? "이 Hunk의 변경만 디스크에서 되돌립니다."
          : "파일이 이후 변경되어 개별 Hunk를 되돌릴 수 없습니다.";
        revertBtn.addEventListener("click", async () => {
          const pid = window.GPTWorkspace?.projectId;
          if (!pid) return;
          revertBtn.disabled = true;
          revertBtn.textContent = "되돌리는 중…";
          try {
            await api("/api/diff-review/hunk", {
              project_id: pid,
              path: file.path,
              hunk,
            });
            window.dispatchEvent(new CustomEvent("gpt-toast", { detail: { text: `${file.path} Hunk를 되돌렸습니다.` } }));
            activeChangeId = null;
            await loadReview();
          } catch (err) {
            window.GPTWorkspace?.notice?.(err.message || "Hunk 되돌리기에 실패했습니다.");
            revertBtn.disabled = false;
            revertBtn.textContent = "↶ Hunk 되돌리기";
          }
        });

        hActions.append(acceptBtn, revertBtn);
        hHead.append(hText, hActions);
        hunkEl.append(hHead);

        const linesWrap = document.createElement("div");
        linesWrap.className = "diff-lines";
        for (const lineObj of hunk.lines || []) {
          const row = document.createElement("div");
          row.className = "diff-line" + (lineObj.type === "add" ? " is-add" : lineObj.type === "del" ? " is-del" : "");

          const addBtn = document.createElement("button");
          addBtn.type = "button";
          addBtn.className = "diff-line-add-comment";
          addBtn.textContent = "+";
          addBtn.title = "이 줄에 코드 리뷰 주석 달기";
          addBtn.setAttribute("aria-label", `${file.path} ${lineObj.new_line || lineObj.old_line || ""}줄에 주석 달기`);
          addBtn.addEventListener("click", () => openLineComment(row, file, hunk, lineObj));

          const oldLn = document.createElement("span");
          oldLn.className = "diff-ln";
          oldLn.textContent = lineObj.old_line != null ? String(lineObj.old_line) : "";

          const newLn = document.createElement("span");
          newLn.className = "diff-ln";
          newLn.textContent = lineObj.new_line != null ? String(lineObj.new_line) : "";

          const sign = document.createElement("span");
          sign.className = "diff-sign";
          sign.textContent = lineObj.type === "add" ? "+" : lineObj.type === "del" ? "-" : " ";

          const txt = document.createElement("span");
          txt.className = "diff-text";
          txt.textContent = lineObj.text || "";

          row.append(addBtn, oldLn, newLn, sign, txt);
          linesWrap.append(row);
        }
        hunkEl.append(linesWrap);
        card.append(hunkEl);
      }
      host.append(card);
    }
  }

  async function loadReview(opts = {}) {
    ensureUI();
    const pid = opts.projectId || window.GPTWorkspace?.projectId;
    if (!pid && !opts.changeId) {
      renderFiles([]);
      return;
    }
    if (opts.changeId !== undefined) activeChangeId = opts.changeId;
    if (opts.runId !== undefined) activeRunId = opts.runId;
    if (opts.source) sourceMode = opts.source;

    const params = new URLSearchParams();
    if (activeChangeId) {
      params.set("change_id", activeChangeId);
    } else {
      params.set("project_id", pid);
      params.set("source", sourceMode);
      if (activeRunId && sourceMode === "changes") params.set("run_id", activeRunId);
    }
    try {
      const data = await api("/api/diff-review?" + params.toString());
      renderFiles(data.files || []);
    } catch (err) {
      const host = ensureUI();
      if (host) {
        host.replaceChildren();
        const p = document.createElement("p");
        p.className = "setting-help";
        p.textContent = err.message || "Diff를 불러오지 못했습니다.";
        host.append(p);
      }
    }
  }

  window.GPTDiffReview = {
    load: loadReview,
    openChange(changeId) {
      sourceMode = "changes";
      activeChangeId = changeId;
      loadReview({ changeId });
    },
  };

  window.addEventListener("gpt-agent-panel-refresh", (e) => {
    if (e.detail.tab === "changes") {
      loadReview({ projectId: e.detail.projectId });
    }
  });
})();
