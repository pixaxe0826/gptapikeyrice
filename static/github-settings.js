"use strict";
(() => {
  const $ = id => document.getElementById(id), agent = window.GPTAgent, ui = window.GPTSettings;
  const section = $("github-settings");
  section.innerHTML = `<form id="github-form" autocomplete="off" class="setting-card">
    <div class="setting-heading"><h4>GitHub</h4><span id="github-badge" class="setting-badge">확인 중</span></div>
    <label class="setting-field" for="github-token"><span>개인 액세스 토큰</span><input id="github-token" type="password" required autocomplete="new-password" maxlength="512"><small class="setting-help">저장소별 권한을 지정할 수 있는 토큰을 입력하세요.</small></label>
    <div class="setting-save" data-save-bar hidden><span>저장하지 않은 토큰</span><button id="github-save" type="submit" data-variant="primary">GitHub 토큰 저장</button></div>
    <div class="setting-actions"><button id="github-reload" type="button">연결 확인</button><button id="github-delete" type="button" data-variant="danger" hidden>GitHub 토큰 삭제</button></div>
    <p id="github-status" class="setting-status" role="status"></p>
    <ul id="github-repos" class="setting-list" hidden></ul><button id="github-more" type="button" hidden>다음 페이지</button>
  </form>`;
  const draft = ui.track($("github-form"));
  let page = 1, busy = false;
  function render(info) {
    const status = $("github-status");
    status.dataset.error = "false";
    ui.checked(status, $("github-badge"), info.connected, info.connected ? info.login + " · 연결 확인" : "저장소 확인");
    $("github-delete").hidden = !info.connected;
    $("github-more").hidden = info.repos.length < 30;
    $("github-repos").hidden = !info.repos.length;
    $("github-repos").replaceChildren(...info.repos.map(repo => {
      const li = document.createElement("li"), link = document.createElement("a");
      link.textContent = repo.full_name + (repo.private ? " · 비공개" : "");
      if (/^https:\/\/github\.com\//.test(repo.html_url || "")) {
        link.href = repo.html_url; link.target = "_blank"; link.rel = "noopener noreferrer";
      }
      li.append(link); return li;
    }));
  }
  async function attempt(operation, change = false) {
    if (busy) return;
    busy = true;
    $("github-save").disabled = true;
    $("github-reload").disabled = true;
    try {
      render(await operation());
      if (change) draft.reset();
    } catch (error) {
      $("github-status").textContent = error.message;
      $("github-status").dataset.error = "true";
    } finally { busy = false; $("github-save").disabled = false; $("github-reload").disabled = false; }
  }
  const load = () => attempt(() => agent.api("/api/github?page=" + page));
  window.addEventListener("gpt-settings-page", ({detail}) => {
    if (detail.section === "integrations" && detail.integration === "github") { page = 1; load(); }
  });
  $("github-reload").onclick = () => { page = 1; load(); };
  $("github-more").onclick = () => { page++; load(); };
  $("github-delete").onclick = async () => {
    if (await ui.confirm("GitHub 토큰 삭제", "이 서버에 저장한 GitHub 토큰을 삭제할까요?")) {
      await attempt(() => agent.api("/api/github/delete", {}), true);
    }
  };
  $("github-form").onsubmit = event => {
    event.preventDefault();
    page = 1;
    attempt(() => agent.api("/api/github", {token:$("github-token").value}), true);
  };
})();
