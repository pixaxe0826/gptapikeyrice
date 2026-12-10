"use strict";
(() => {
  const agent = window.GPTAgent;
  const labels = {completed:"작업 완료", failed:"작업 실패", waiting_approval:"승인 대기"};
  const section = document.createElement("details");
  section.className = "settings-section";
  section.id = "notification-settings";
  section.innerHTML = `<summary>알림</summary>
    <fieldset id="browser-events"><legend>탭이 숨겨진 경우</legend></fieldset>
    <button id="enable-browser-notifications" type="button">브라우저 알림 허용</button>
    <fieldset id="webhook-events"><legend>웹훅</legend></fieldset>
    <label class="field-label" for="webhook-url">공개 HTTPS 주소</label>
    <input id="webhook-url" type="password" autocomplete="new-password">
    <label class="toggle-row"><span>저장된 주소 삭제</span><input id="remove-webhook" type="checkbox"></label>
    <div class="agent-actions"><button id="save-notifications" type="button">알림 설정 저장</button><button id="test-webhook" type="button">웹훅 연결 시험</button></div>
    <p id="notifications-status" class="field-hint" role="status"></p>`;
  document.getElementById("settings-danger").before(section);
  const $ = id => document.getElementById(id);
  let prefs = {browser_events:[], webhook_events:[], webhook_configured:false};
  const report = text => { $("notifications-status").textContent = text; };

  for (const group of ["browser", "webhook"]) {
    for (const [event, name] of Object.entries(labels)) {
      const label = document.createElement("label");
      label.className = "toggle-row";
      const input = document.createElement("input");
      input.type = "checkbox";
      input.value = event;
      label.append(document.createTextNode(name), input);
      $(group + "-events").append(label);
    }
  }
  function render(value) {
    prefs = value;
    for (const group of ["browser", "webhook"]) {
      for (const input of $(group + "-events").querySelectorAll("input")) {
        input.checked = prefs[group + "_events"].includes(input.value);
      }
    }
    $("test-webhook").disabled = !prefs.webhook_configured;
    $("remove-webhook").disabled = !prefs.webhook_configured;
    $("webhook-url").placeholder = prefs.webhook_configured ? "저장됨 · 비워 두면 유지" : "https://…";
  }
  const selected = group => [...$(group + "-events").querySelectorAll("input:checked")].map(input => input.value);
  const reload = () => agent.api("/api/notifications").then(render);
  agent.ready.then(enabled => { if (enabled) reload().catch(() => {}); });
  section.addEventListener("toggle", () => { if (section.open) reload().catch(error => report(error.message)); });
  $("enable-browser-notifications").onclick = async () => {
    if (!("Notification" in window)) { report("이 브라우저에서는 알림을 사용할 수 없습니다."); return; }
    const permission = await Notification.requestPermission();
    report(permission === "granted" ? "브라우저 알림이 허용됐습니다." : "브라우저 알림이 허용되지 않았습니다.");
  };
  $("save-notifications").onclick = async () => {
    try {
      const value = await agent.api("/api/notifications", {
        browser_events:selected("browser"), webhook_events:selected("webhook"),
        webhook_url:$("webhook-url").value, remove_url:$("remove-webhook").checked,
      });
      $("webhook-url").value = "";
      $("remove-webhook").checked = false;
      render(value);
      report("알림 설정을 저장했습니다.");
    } catch (error) { report(error.message); }
  };
  $("test-webhook").onclick = async () => {
    try { await agent.api("/api/notifications/test", {}); report("웹훅 연결에 성공했습니다."); }
    catch (error) { report(error.message); }
  };
  document.getElementById("settings-dialog").addEventListener("close", () => { $("webhook-url").value = ""; });

  const since = Date.now();
  window.addEventListener("gpt-agent-event", ({detail:{run, event}}) => {
    const state = event.type.startsWith("run.") ? event.type.slice(4) : "";
    if (!document.hidden || !prefs.browser_events.includes(state) || !("Notification" in window)
        || Notification.permission !== "granted" || Date.parse(event.created_at) < since) return;
    try {
      const notification = new Notification("GPT Local · " + labels[state], {tag:run.id + ":" + event.seq});
      notification.onclick = () => {
        window.focus();
        window.dispatchEvent(new CustomEvent("gpt-open-source", {detail:{chat_id:run.chat_id}}));
        notification.close();
      };
    } catch { /* The browser may withdraw permission while a run is open. */ }
  });
})();
