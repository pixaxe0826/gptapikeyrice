/* LSP (Language Server Protocol) status, diagnostics runner, and server config UI. */
"use strict";
(() => {
  const api = window.GPTAgent?.api;
  const $ = (id) => document.getElementById(id);
  let statusData = null;
  let lastDiagnostics = null;

  function render() {
    const host = $("agent-lsp");
    if (!host) return;
    host.replaceChildren();

    const infoCard = document.createElement("section");
    infoCard.className = "setting-card";
    infoCard.innerHTML = `
      <div class="setting-heading">
        <h4>LSP 언어 서버 상태</h4>
        <button type="button" id="lsp-refresh-btn">새로고침</button>
      </div>
      <p class="setting-help">설치된 외부 LSP 서버(pyright, typescript-language-server, gopls, rust-analyzer 등)를 자동 연동하고, 미설치 언어는 내장 AST·구문 분석기로 자동 폴백합니다.</p>
      <div id="lsp-lang-grid" class="lsp-lang-grid"></div>
    `;
    host.append(infoCard);

    const grid = infoCard.querySelector("#lsp-lang-grid");
    const langs = statusData?.languages || {};
    for (const [lang, meta] of Object.entries(langs)) {
      const card = document.createElement("div");
      card.className = "lsp-lang-card";
      const label = meta.lsp_available
        ? `LSP 연결 가능 (${(meta.command?.[0] || "").split(/[\\/]/).at(-1)})`
        : meta.fallback_available
          ? "내장 AST 분석기 활성"
          : "미설치";
      const strong = document.createElement("strong");
      strong.textContent = lang + (meta.active ? " ●" : "");
      const small = document.createElement("small");
      small.textContent = label;
      card.append(strong, small);
      grid.append(card);
    }
    infoCard.querySelector("#lsp-refresh-btn").addEventListener("click", () => refresh());

    // On-demand file diagnostic check
    const diagCard = document.createElement("section");
    diagCard.className = "setting-card";
    diagCard.style.marginTop = "10px";
    diagCard.innerHTML = `
      <h4>파일 LSP 진단 실행</h4>
      <form id="lsp-diag-form" class="setting-actions" style="flex-wrap:nowrap;">
        <input id="lsp-diag-path" type="text" placeholder="프로젝트 상대 경로 (예: app.py)" style="flex:1;min-width:0;">
        <button type="submit" class="primary-button">진단</button>
      </form>
      <p id="lsp-diag-meta" class="setting-help" role="status"></p>
      <ul id="lsp-diag-list" class="lsp-diag-list"></ul>
    `;
    host.append(diagCard);

    const pathInput = diagCard.querySelector("#lsp-diag-path");
    const metaEl = diagCard.querySelector("#lsp-diag-meta");
    const listEl = diagCard.querySelector("#lsp-diag-list");

    if (lastDiagnostics) {
      pathInput.value = lastDiagnostics.path || "";
      metaEl.textContent = `${lastDiagnostics.path} · 엔진: ${lastDiagnostics.engine} · 문제 ${lastDiagnostics.diagnostics.length}개`;
      for (const item of lastDiagnostics.diagnostics) {
        const li = document.createElement("li");
        li.className = "lsp-diag-item " + (item.severity === "error" ? "is-error" : "is-warning");
        const btn = document.createElement("button");
        btn.type = "button";
        btn.textContent = `${item.line}:${item.character} · [${item.severity}] ${item.code ? item.code + " " : ""}${item.message}`;
        btn.addEventListener("click", () => {
          const pid = window.GPTWorkspace?.projectId;
          if (!pid) return;
          window.GPTWorkspace.selectTab("files", false);
          window.GPTFileEditor?.open(pid, lastDiagnostics.path);
        });
        li.append(btn);
        listEl.append(li);
      }
    }

    diagCard.querySelector("#lsp-diag-form").addEventListener("submit", async (e) => {
      e.preventDefault();
      const pid = window.GPTWorkspace?.projectId;
      const targetPath = pathInput.value.trim();
      if (!pid || !targetPath) {
        metaEl.textContent = "프로젝트와 파일 경로를 입력하세요.";
        return;
      }
      metaEl.textContent = "진단 실행 중…";
      try {
        lastDiagnostics = await api("/api/lsp/diagnostics", { project_id: pid, path: targetPath });
        render();
      } catch (err) {
        metaEl.textContent = err.message || "진단에 실패했습니다.";
      }
    });
  }

  async function refresh() {
    if (!api) return;
    const pid = window.GPTWorkspace?.projectId;
    const url = "/api/lsp/status" + (pid ? "?project_id=" + encodeURIComponent(pid) : "");
    try {
      statusData = await api(url);
      render();
    } catch { /* Non-fatal */ }
  }

  window.GPTLSP = { refresh };
  window.addEventListener("gpt-agent-panel-refresh", (e) => {
    if (e.detail.tab === "lsp") refresh();
  });
})();
