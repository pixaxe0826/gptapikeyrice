/* Offline Mermaid diagram renderer + Side-Pane Rich Artifacts viewer (v1/v2 history, sandboxed HTML). */
"use strict";
(() => {
  const api = window.GPTAgent?.api;
  const $ = (id) => document.getElementById(id);
  let mermaidSeq = 0;
  let lastTheme = null;
  let activeChatId = null;
  let artifactsList = [];
  let selectedId = null;
  let selectedDetail = null;
  let viewMode = "preview"; // "preview" | "source"

  function initMermaid() {
    if (!window.mermaid) return false;
    const theme = document.documentElement.dataset.theme === "light" ? "default" : "dark";
    if (lastTheme !== theme) {
      window.mermaid.initialize({
        startOnLoad: false,
        theme,
        securityLevel: "strict",
        fontFamily: "inherit",
      });
      lastTheme = theme;
    }
    return true;
  }

  async function renderMermaidSvg(code, container) {
    if (!initMermaid()) {
      container.innerHTML = `<div class="mermaid-error">Mermaid 라이브러리를 불러오지 못했습니다.</div>`;
      return "";
    }
    const renderId = "mmd-" + (++mermaidSeq);
    try {
      const { svg } = await window.mermaid.render(renderId, code);
      const cleanSvg = window.DOMPurify
        ? window.DOMPurify.sanitize(svg, { USE_PROFILES: { svg: true, svgFilters: true }, ADD_TAGS: ["foreignObject"] })
        : svg;
      container.innerHTML = cleanSvg;
      return cleanSvg;
    } catch (err) {
      document.getElementById("d" + renderId)?.remove();
      const errDiv = document.createElement("div");
      errDiv.className = "mermaid-error";
      errDiv.textContent = "다이어그램 렌더링 오류: " + String(err?.message || "문법을 확인하세요.").slice(0, 180);
      container.replaceChildren(errDiv);
      return "";
    }
  }

  function enhanceMermaidBlock(codeBlockEl, rawCode) {
    if (!codeBlockEl || codeBlockEl.dataset.mermaidEnhanced) return;
    codeBlockEl.dataset.mermaidEnhanced = "1";
    const pre = codeBlockEl.querySelector("pre");
    const actions = codeBlockEl.querySelector(".code-actions");
    if (!pre || !actions) return;

    const diagramWrap = document.createElement("div");
    diagramWrap.className = "mermaid-diagram-wrap";
    diagramWrap.dataset.mermaidSource = rawCode;
    diagramWrap.innerHTML = `<span class="setting-help">Mermaid 다이어그램 렌더링 중…</span>`;
    pre.hidden = true;
    pre.before(diagramWrap);

    let showingCode = false;
    let lastSvg = "";
    const toggleBtn = document.createElement("button");
    toggleBtn.type = "button";
    toggleBtn.textContent = "코드 보기";
    toggleBtn.addEventListener("click", () => {
      showingCode = !showingCode;
      pre.hidden = !showingCode;
      diagramWrap.hidden = showingCode;
      toggleBtn.textContent = showingCode ? "다이어그램 보기" : "코드 보기";
    });

    const openArtBtn = document.createElement("button");
    openArtBtn.type = "button";
    openArtBtn.textContent = "아티팩트로 열기";
    openArtBtn.addEventListener("click", () => promoteToArtifact({
      title: "Mermaid 다이어그램",
      kind: "mermaid",
      language: "mermaid",
      content: rawCode,
    }));

    const copySvgBtn = document.createElement("button");
    copySvgBtn.type = "button";
    copySvgBtn.textContent = "SVG 복사";
    copySvgBtn.addEventListener("click", async () => {
      if (!lastSvg) return;
      try {
        await navigator.clipboard.writeText(lastSvg);
        copySvgBtn.textContent = "복사됨";
        setTimeout(() => { copySvgBtn.textContent = "SVG 복사"; }, 1400);
      } catch {}
    });

    actions.prepend(toggleBtn, openArtBtn, copySvgBtn);
    renderMermaidSvg(rawCode, diagramWrap).then((svg) => { lastSvg = svg; });
  }

  function enhanceRichCodeBlock(codeBlockEl, lang, rawCode) {
    if (!codeBlockEl || codeBlockEl.dataset.artifactEnhanced) return;
    const low = (lang || "").toLowerCase();
    if (low === "mermaid") {
      enhanceMermaidBlock(codeBlockEl, rawCode);
      codeBlockEl.dataset.artifactEnhanced = "1";
      return;
    }
    if (!["html", "htm", "svg", "markdown", "md"].includes(low)) return;
    codeBlockEl.dataset.artifactEnhanced = "1";
    const actions = codeBlockEl.querySelector(".code-actions");
    if (!actions) return;
    const kind = low === "svg" ? "svg" : (low === "html" || low === "htm") ? "html" : "markdown";
    const btn = document.createElement("button");
    btn.type = "button";
    btn.textContent = "아티팩트로 열기";
    btn.addEventListener("click", () => promoteToArtifact({
      title: kind === "html" ? "HTML 프리뷰" : kind === "svg" ? "SVG 그래픽" : "Markdown 문서",
      kind,
      language: low,
      content: rawCode,
    }));
    actions.prepend(btn);
  }

  async function promoteToArtifact({ title, kind, content, language = "" }) {
    try {
      const res = await api("/api/rich-artifacts", {
        title,
        kind,
        content,
        language,
        chat_id: activeChatId,
        project_id: window.GPTWorkspace?.projectId || null,
      });
      await openArtifact(res.artifact.id);
    } catch (err) {
      window.dispatchEvent(new CustomEvent("gpt-toast", { detail: { text: err.message || "아티팩트를 열지 못했습니다." } }));
    }
  }

  async function openArtifact(artifactId, version = null) {
    if (window.GPTWorkspace) {
      window.GPTWorkspace.open(true, false);
      await window.GPTWorkspace.selectTab("artifacts", false);
    }
    selectedId = artifactId;
    await refreshPanel({ openId: artifactId, version });
  }

  function downloadArtifact(detail) {
    const extMap = { markdown: "md", mermaid: "mmd", html: "html", svg: "svg", code: detail.language || "txt" };
    const ext = extMap[detail.kind] || "txt";
    const name = (detail.title || "artifact").replace(/[^\w가-힣.-]+/g, "_").slice(0, 60) + `.v${detail.version}.${ext}`;
    const blob = new Blob([detail.content || ""], { type: "text/plain;charset=utf-8" });
    const url = URL.createObjectURL(blob);
    const a = document.createElement("a");
    a.href = url;
    a.download = name;
    a.click();
    setTimeout(() => URL.revokeObjectURL(url), 1000);
  }

  function renderPanel() {
    const host = $("agent-artifacts");
    if (!host) return;
    host.replaceChildren();

    const listWrap = document.createElement("div");
    listWrap.className = "artifact-list";
    if (!artifactsList.length) {
      const empty = document.createElement("p");
      empty.className = "setting-help";
      empty.textContent = "저장된 아티팩트가 없습니다. 에이전트가 create_artifact로 생성하거나 채팅의 Mermaid·HTML·SVG 블록에서 '아티팩트로 열기'를 누르세요.";
      host.append(empty);
      return;
    }

    for (const item of artifactsList) {
      const row = document.createElement("button");
      row.type = "button";
      row.className = "artifact-row";
      row.setAttribute("aria-current", String(item.id === selectedId));
      const left = document.createElement("span");
      left.textContent = item.title;
      const right = document.createElement("span");
      right.className = "setting-badge";
      right.textContent = `${item.kind.toUpperCase()} · v${item.current_version}`;
      row.append(left, right);
      row.addEventListener("click", () => loadDetail(item.id));
      listWrap.append(row);
    }
    host.append(listWrap);

    if (!selectedDetail) return;
    const d = selectedDetail;

    const viewer = document.createElement("section");
    viewer.className = "artifact-viewer";

    const head = document.createElement("div");
    head.className = "artifact-viewer-head";
    const title = document.createElement("strong");
    title.textContent = d.title;

    const controls = document.createElement("div");
    controls.className = "setting-actions";

    if ((d.versions || []).length > 1) {
      const verSel = document.createElement("select");
      verSel.setAttribute("aria-label", "아티팩트 버전");
      for (const v of d.versions) {
        const opt = new Option(`v${v.version}${v.note ? " · " + v.note.slice(0, 18) : ""}`, String(v.version));
        opt.selected = v.version === d.version;
        verSel.add(opt);
      }
      verSel.addEventListener("change", () => loadDetail(d.id, Number(verSel.value)));
      controls.append(verSel);
    }

    const modeBtn = document.createElement("button");
    modeBtn.type = "button";
    modeBtn.textContent = viewMode === "preview" ? "소스 코드" : "미리보기";
    modeBtn.addEventListener("click", () => {
      viewMode = viewMode === "preview" ? "source" : "preview";
      renderPanel();
    });

    const annBtn = document.createElement("button");
    annBtn.type = "button";
    annBtn.textContent = "💬 주석";
    annBtn.title = "이 아티팩트를 인용해 수정 지시 주석 추가";
    annBtn.addEventListener("click", () => {
      const note = prompt(`"${d.title}" (v${d.version})에 대한 수정 지시나 주석을 입력하세요:`);
      if (!note || !note.trim()) return;
      const snippet = (d.content || "").slice(0, 260);
      window.GPTAnnotations?.addCodeComment?.({
        path: `Artifact:${d.title} (v${d.version})`,
        line: 1,
        quote: `[Artifact: ${d.title} v${d.version}]\n${snippet}`,
        comment: note.trim(),
      });
      window.dispatchEvent(new CustomEvent("gpt-toast", { detail: { text: "아티팩트 주석을 입력창에 추가했습니다." } }));
    });

    const dlBtn = document.createElement("button");
    dlBtn.type = "button";
    dlBtn.textContent = "다운로드";
    dlBtn.addEventListener("click", () => downloadArtifact(d));

    const delBtn = document.createElement("button");
    delBtn.type = "button";
    delBtn.textContent = "삭제";
    delBtn.addEventListener("click", async () => {
      await api(`/api/rich-artifacts/${encodeURIComponent(d.id)}/delete`, {});
      selectedId = null;
      selectedDetail = null;
      await refreshPanel();
    });

    controls.append(modeBtn, annBtn, dlBtn, delBtn);
    head.append(title, controls);
    viewer.append(head);

    const body = document.createElement("div");
    body.className = "artifact-viewer-body";

    if (viewMode === "source" || d.kind === "code") {
      const pre = document.createElement("pre");
      pre.className = "agent-log";
      pre.textContent = d.content || "";
      body.append(pre);
    } else if (d.kind === "mermaid") {
      const mWrap = document.createElement("div");
      mWrap.className = "mermaid-diagram-wrap";
      mWrap.dataset.mermaidSource = d.content || "";
      body.append(mWrap);
      renderMermaidSvg(d.content || "", mWrap);
    } else if (d.kind === "html") {
      const iframe = document.createElement("iframe");
      iframe.className = "artifact-sandbox-frame";
      iframe.setAttribute("sandbox", "allow-scripts");
      iframe.title = d.title;
      iframe.src = `/api/rich-artifacts/${encodeURIComponent(d.id)}/sandbox?version=${encodeURIComponent(d.version)}`;
      body.append(iframe);
    } else if (d.kind === "svg") {
      const svgHost = document.createElement("div");
      svgHost.className = "artifact-svg-host";
      svgHost.innerHTML = window.DOMPurify
        ? window.DOMPurify.sanitize(d.content || "", { USE_PROFILES: { svg: true, svgFilters: true } })
        : "";
      body.append(svgHost);
    } else {
      const md = document.createElement("div");
      md.className = "markdown";
      if (window.GPTMarkdown) window.GPTMarkdown(md, d.content || "", true);
      else md.textContent = d.content || "";
      body.append(md);
    }

    viewer.append(body);
    host.append(viewer);
  }

  async function loadDetail(artifactId, version = null) {
    selectedId = artifactId;
    const url = `/api/rich-artifacts/${encodeURIComponent(artifactId)}` + (version ? `?version=${encodeURIComponent(version)}` : "");
    try {
      const res = await api(url);
      selectedDetail = res.artifact;
      renderPanel();
    } catch (err) {
      window.GPTWorkspace?.notice?.(err.message || "아티팩트를 불러오지 못했습니다.");
    }
  }

  async function refreshPanel(opts = {}) {
    const params = new URLSearchParams();
    if (activeChatId) params.set("chat_id", activeChatId);
    const pid = window.GPTWorkspace?.projectId;
    if (pid) params.set("project_id", pid);
    try {
      const data = await api("/api/rich-artifacts?" + params.toString());
      artifactsList = data.artifacts || [];
      const targetId = opts.openId || (artifactsList.some((a) => a.id === selectedId) ? selectedId : artifactsList[0]?.id) || null;
      selectedId = targetId;
      if (targetId) {
        await loadDetail(targetId, opts.version || null);
      } else {
        selectedDetail = null;
        renderPanel();
      }
    } catch {
      renderPanel();
    }
  }

  window.GPTArtifacts = {
    enhanceRichCodeBlock,
    promoteToArtifact,
    openArtifact,
    refreshPanel,
  };

  window.addEventListener("gpt-agent-chat", (e) => {
    activeChatId = e.detail.chatId;
    selectedId = null;
    selectedDetail = null;
    if (window.GPTWorkspace?.tab === "artifacts") refreshPanel();
  });
  window.addEventListener("gpt-agent-panel-refresh", (e) => {
    if (e.detail.tab === "artifacts") refreshPanel();
  });
  window.addEventListener("gpt-agent-event", (e) => {
    const { run, event } = e.detail;
    if (run.chat_id === activeChatId && event.type === "artifact.updated") {
      if (window.GPTWorkspace?.tab === "artifacts") {
        refreshPanel({ openId: event.data.id });
      }
    }
  });

  // Automatically re-render rendered Mermaid diagrams when user switches Dark <-> Light theme
  if (typeof MutationObserver !== "undefined") {
    new MutationObserver(() => {
      const nextTheme = document.documentElement.dataset.theme === "light" ? "default" : "dark";
      if (lastTheme === nextTheme) return;
      document.querySelectorAll(".mermaid-diagram-wrap[data-mermaid-source]").forEach((el) => {
        const src = el.dataset.mermaidSource;
        if (src) renderMermaidSvg(src, el);
      });
    }).observe(document.documentElement, { attributes: true, attributeFilter: ["data-theme"] });
  }
})();
