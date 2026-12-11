"use strict";
(() => {
  const dialog = document.getElementById("settings-dialog");
  const scroll = dialog.querySelector(".settings-scroll");
  const confirmDialog = document.getElementById("confirm-dialog");
  const edits = new Map();
  let section = "model", integration = "github";

  function select(group, key, value) {
    for (const button of dialog.querySelectorAll(`[data-${group}-page]`)) {
      const active = button.dataset[key] === value;
      if (active) button.setAttribute("aria-current", "true");
      else button.removeAttribute("aria-current");
    }
    for (const panel of dialog.querySelectorAll(`[data-${group}-panel]`)) {
      panel.hidden = panel.getAttribute("data-" + group + "-panel") !== value;
    }
  }
  function show(next, which = integration) {
    section = next;
    integration = which;
    select("settings", "settingsPage", section);
    select("integration", "integrationPage", integration);
    scroll.scrollTop = 0;
    const active = dialog.querySelector(".settings-nav [aria-current]");
    active.scrollIntoView({block:"nearest", inline:"nearest"});
    window.dispatchEvent(new CustomEvent("gpt-settings-page", {detail:{section, integration}}));
  }
  function confirm(title, message, label = "삭제", danger = true) {
    if (confirmDialog.open) return Promise.resolve(false);
    const button = document.getElementById("confirm-ok");
    document.getElementById("confirm-title").textContent = title;
    document.getElementById("confirm-text").textContent = message;
    button.textContent = label;
    button.classList.toggle("is-danger", danger);
    confirmDialog.returnValue = "";
    confirmDialog.showModal();
    const cancel = document.getElementById("confirm-cancel");
    cancel.focus();
    return new Promise(resolve => {
      function finish(confirmed) {
        confirmDialog.removeEventListener("cancel", escape);
        confirmDialog.close();
        resolve(confirmed);
      }
      const escape = event => { event.preventDefault(); finish(false); };
      confirmDialog.addEventListener("cancel", escape);
      cancel.onclick = () => finish(false);
      button.onclick = () => finish(true);
    });
  }
  async function discard(root) {
    const pending = [...edits].filter(([form, state]) => root.contains(form) && state.dirty());
    if (!pending.length) return true;
    if (!await confirm("저장하지 않은 변경", "저장하지 않은 입력을 버릴까요?", "변경 버리기")) return false;
    for (const [, state] of pending) state.reset();
    return true;
  }
  let closing = false;
  async function close() {
    if (closing) return false;
    closing = true;
    try {
      if (!await discard(dialog)) return false;
      dialog.close();
      return true;
    }
    finally { closing = false; }
  }
  function track(form, {
    snapshot = () => [...form.querySelectorAll("input,select,textarea")].filter(input => !input.hasAttribute("data-ignore-dirty"))
      .map(input => input.type === "checkbox" || input.type === "radio" ? input.checked : input.value),
    reset = () => form.reset(),
  } = {}) {
    let baseline = JSON.stringify(snapshot());
    const dirty = () => baseline !== JSON.stringify(snapshot());
    const update = () => {
      const bar = form.querySelector("[data-save-bar]");
      if (bar) bar.hidden = !dirty();
    };
    const state = {
      dirty, update,
      saved() { baseline = JSON.stringify(snapshot()); update(); },
      reset() { reset(); state.saved(); },
    };
    edits.set(form, state);
    form.addEventListener("input", update);
    form.addEventListener("change", update);
    update();
    return state;
  }
  function checked(status, badge, connected, message = "저장소 확인") {
    badge.textContent = connected ? "연결됨" : "연결 안 됨";
    badge.dataset.connected = String(connected);
    status.textContent = message + " · " + new Date().toLocaleTimeString("ko-KR", {hour:"2-digit", minute:"2-digit"});
  }
  function button(label, onClick, variant = "secondary") {
    const element = document.createElement("button");
    element.type = "button";
    element.textContent = label;
    element.dataset.variant = variant;
    element.onclick = onClick;
    return element;
  }
  function disclosure(label, content, expanded = false) {
    const container = document.createElement("div");
    container.className = "setting-disclosure";
    const trigger = button(label, () => set(content.hidden));
    function set(open) {
      trigger.setAttribute("aria-expanded", String(open));
      content.hidden = !open;
    }
    if (content.id) trigger.setAttribute("aria-controls", content.id);
    set(expanded); container.append(trigger,content);
    return container;
  }
  function scopePanels({tab, label, home, page = "integrations", view = tab, mount}) {
    const global = document.getElementById(home);
    const workspace = window.GPTWorkspace;
    const project = document.createElement("section");
    project.id = "agent-" + tab;
    project.className = "agent-section settings-surface";
    project.hidden = true;
    const projectHeading = document.createElement("div");
    projectHeading.className = "setting-heading";
    const title = document.createElement("h3");
    title.textContent = label;
    const globalLink = button("전역 설정 열기", async () => {
      if (await discard(project)) window.dispatchEvent(new CustomEvent("gpt-settings-open", {detail:{section:page, integration:view}}));
    });
    projectHeading.append(title, globalLink);
    const projectEditor = document.createElement("div");
    const noProject = document.createElement("p");
    noProject.className = "setting-help";
    noProject.textContent = "프로젝트를 연결하면 이곳에서 프로젝트 설정을 편집할 수 있습니다.";
    project.append(projectHeading, noProject, projectEditor);
    workspace.panel.append(project);
    const globalView = mount(global, "", true);
    const projectView = mount(projectEditor, "project-", false);
    let projectId = null;
    window.addEventListener("gpt-settings-page", event => {
      if (event.detail.section === page && (page !== "integrations" || event.detail.integration === view)) globalView.open();
    });
    window.addEventListener("gpt-agent-panel-refresh", async event => {
      if (event.detail.tab !== tab) return;
      const next = event.detail.projectId;
      if (projectId !== next && !await discard(project)) return;
      projectId = next;
      noProject.hidden = !!next;
      projectEditor.hidden = !next;
      workspace.guide?.(tab,!next);
      if (next) projectView.open(next);
    });
  }

  dialog.querySelector(".settings-nav").onclick = event => {
    const target = event.target.closest("[data-settings-page]");
    if (target) show(target.dataset.settingsPage);
  };
  dialog.querySelector(".settings-subnav").onclick = event => {
    const target = event.target.closest("[data-integration-page]");
    if (target) show("integrations", target.dataset.integrationPage);
  };
  dialog.addEventListener("cancel", event => { event.preventDefault(); close(); });
  document.getElementById("close-settings").onclick = close;
  window.GPTSettings = {show, close, discard, track, confirm, checked, button, disclosure, scopePanels};
})();
