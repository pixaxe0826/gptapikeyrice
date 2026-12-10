"use strict";
(() => {
  const $ = id => document.getElementById(id);
  const agent = window.GPTAgent, ui = window.GPTSettings;
  const form = document.createElement("form");
  form.className = "setting-card";
  form.autocomplete = "off";
  form.innerHTML = `<div class="setting-heading"><h4>Claude API 키</h4><span id="anthropic-badge" class="setting-badge">확인 중</span></div>
    <label class="setting-field" for="anthropic-key"><span>새 키</span><input id="anthropic-key" type="password" required autocomplete="new-password" maxlength="512"></label>
    <div class="setting-save" data-save-bar hidden><span>저장하지 않은 키</span><button id="save-anthropic-key" type="submit" data-variant="primary">Claude 키 저장</button></div>
    <div class="setting-actions"><button id="anthropic-delete" type="button" data-variant="danger" hidden>Claude 키 삭제</button></div>
    <p id="anthropic-status" class="setting-status" role="status"></p>`;
  $("provider-keys").insertBefore(form, $("admin-key-form"));
  const draft = ui.track(form), input = $("anthropic-key"), status = $("anthropic-status");
  let generation = 0;
  async function update(operation, changed = false, message) {
    const ticket = ++generation;
    try {
      const {configured} = await operation();
      if (ticket !== generation) return;
      status.dataset.error = "false";
      ui.checked(status, $("anthropic-badge"), configured, message);
      $("anthropic-delete").hidden = !configured;
      if (changed) {
        draft.reset();
        window.dispatchEvent(new CustomEvent("gpt-anthropic-key", {detail:{configured}}));
      }
    } catch (error) {
      if (ticket === generation) { status.textContent = error.message; status.dataset.error = "true"; }
    }
  }
  window.addEventListener("gpt-settings-page", event => {
    if (event.detail.section === "keys" && !$("save-anthropic-key").disabled) update(() => agent.api("/api/providers/anthropic"));
  });
  form.onsubmit = async event => {
    event.preventDefault();
    $("save-anthropic-key").disabled = true;
    try { await update(() => agent.api("/api/providers/anthropic", {key:input.value}), true, "연결 확인"); }
    finally { $("save-anthropic-key").disabled = false; }
  };
  $("anthropic-delete").onclick = async () => {
    if (await ui.confirm("Claude 키 삭제", "이 서버에 저장한 Claude API 키를 삭제할까요?")) {
      await update(() => agent.api("/api/providers/anthropic/delete", {}), true, "삭제됨");
    }
  };
})();
