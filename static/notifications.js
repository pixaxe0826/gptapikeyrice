"use strict";
(() => {
  const agent = window.GPTAgent, ui = window.GPTSettings;
  const labels = {completed:"작업 완료", failed:"작업 실패", waiting_approval:"승인 대기"};
  const $ = id => document.getElementById(id);
  $("notification-settings").innerHTML = `<section class="setting-card">
    <h4>브라우저 알림</h4><p class="setting-help">다른 탭을 보고 있을 때 선택한 이벤트를 알립니다.</p>
    <div id="browser-events"></div>
    <div class="setting-actions"><button id="enable-browser-notifications" type="button" aria-describedby="browser-alert-help">브라우저 알림 허용</button></div>
    <p id="browser-alert-help" class="setting-help"></p>
  </section>
  <section class="setting-card">
    <div class="setting-heading"><h4>웹훅</h4><span id="webhook-badge" class="setting-badge">확인 중</span></div>
    <p class="setting-help">선택한 이벤트의 대화 제목, 상태, 링크를 보냅니다.</p>
    <div id="webhook-events"></div>
    <form id="webhook-form" autocomplete="off">
      <label class="setting-field" for="webhook-url"><span>공개 HTTPS 주소</span><input id="webhook-url" type="password" autocomplete="new-password" required></label>
      <div class="setting-save" data-save-bar hidden><span>저장하지 않은 주소</span><button id="save-notifications" type="submit" data-variant="primary">주소 저장</button></div>
    </form>
    <div class="setting-actions"><button id="test-webhook" type="button" aria-describedby="webhook-test-help">연결 시험</button><button id="remove-webhook" type="button" data-variant="danger" hidden>웹훅 주소 삭제</button></div>
    <p id="webhook-test-help" class="setting-help"></p>
  </section>
  <p id="notifications-status" class="setting-status" role="status"></p>`;
  let prefs = {browser_events:[], webhook_events:[], webhook_configured:false}, loaded = false, busy = false;
  const draft = ui.track($("webhook-form"));
  function report(message, error = false) {
    $("notifications-status").textContent = message;
    $("notifications-status").dataset.error = String(error);
  }
  function updatePermission() {
    const permission = window.Notification?.permission;
    const help = !permission ? "이 브라우저는 알림을 지원하지 않습니다." : permission === "denied"
      ? "브라우저 사이트 설정에서 알림을 허용할 수 있습니다." : permission === "granted"
      ? "브라우저에서 알림을 허용했습니다." : "브라우저의 알림 권한이 필요합니다.";
    $("browser-alert-help").textContent = help;
    $("enable-browser-notifications").disabled = permission !== "default";
  }
  function render(value) {
    prefs = value;
    loaded = true;
    for (const group of ["browser", "webhook"]) {
      for (const input of $(group + "-events").querySelectorAll("input")) {
        input.checked = prefs[group + "_events"].includes(input.value);
        input.disabled = busy;
      }
    }
    $("test-webhook").disabled = !value.webhook_configured;
    $("webhook-test-help").textContent = value.webhook_configured ? "" : "주소를 저장한 뒤에 연결을 시험할 수 있습니다.";
    $("remove-webhook").hidden = !value.webhook_configured;
    $("webhook-badge").textContent = value.webhook_configured ? "주소 저장됨" : "주소 없음";
    $("webhook-badge").dataset.connected = String(value.webhook_configured);
    $("webhook-url").placeholder = value.webhook_configured ? "새 주소를 입력하여 교체" : "https://…";
  }
  function selected(group) {
    return [...$(group + "-events").querySelectorAll("input:checked")].map(input => input.value);
  }
  async function save(changes) {
    if (busy || !loaded) return false;
    const body = {browser_events:selected("browser"), webhook_events:selected("webhook"), ...changes};
    busy = true;
    $("save-notifications").disabled = true;
    for (const input of $("notification-settings").querySelectorAll('input[role="switch"]')) input.disabled = true;
    try {
      prefs = await agent.api("/api/notifications", body);
      report("저장됨");
      return true;
    } catch (error) {
      report(error.message, true);
      return false;
    } finally {
      busy = false;
      $("save-notifications").disabled = false;
      render(prefs);
    }
  }
  for (const group of ["browser", "webhook"]) {
    for (const [event, name] of Object.entries(labels)) {
      const label = document.createElement("label"), input = document.createElement("input");
      label.className = "setting-switch-row";
      input.type = "checkbox";
      input.setAttribute("role", "switch");
      input.value = event;
      input.disabled = true;
      input.onchange = () => save({});
      label.append(document.createTextNode(name), input);
      $(group + "-events").append(label);
    }
  }
  async function reload() {
    if (busy) return;
    try { render(await agent.api("/api/notifications")); }
    catch (error) { report(error.message, true); }
  }
  agent.ready.then(enabled => { if (enabled) reload(); });
  window.addEventListener("gpt-settings-page", ({detail}) => {
    if (detail.section === "notifications") { updatePermission(); reload(); }
  });
  $("enable-browser-notifications").onclick = async () => { await Notification.requestPermission(); updatePermission(); };
  $("webhook-form").onsubmit = async event => {
    event.preventDefault();
    if (await save({webhook_url:$("webhook-url").value})) draft.reset();
  };
  $("remove-webhook").onclick = async () => {
    if (await ui.confirm("웹훅 주소 삭제", "저장된 웹훅 주소를 삭제할까요?")) {
      await save({remove_url:true});
    }
  };
  $("test-webhook").onclick = async () => {
    $("test-webhook").disabled = true;
    $("webhook-test-help").textContent = "연결을 확인 중입니다.";
    try { await agent.api("/api/notifications/test", {}); report("연결됨 · " + new Date().toLocaleTimeString("ko-KR")); }
    catch (error) { report(error.message, true); }
    finally { render(prefs); }
  };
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
