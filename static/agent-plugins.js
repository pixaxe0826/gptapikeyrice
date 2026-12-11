"use strict";
(() => {
  const agent = window.GPTAgent, ui = window.GPTSettings;
  ui.scopePanels({
    tab:"plugins", label:"플러그인", home:"plugin-settings", view:"plugins",
    mount(root, prefix, global) {
      root.innerHTML = `<form id="plugin-install" class="setting-card">
        <div class="setting-heading"><h4>플러그인 설치</h4><span class="setting-badge">${global ? "전역" : "프로젝트"}</span></div>
        <div class="settings-grid">
          <label class="setting-field"><span>설치 원본</span><select id="plugins-source-type"><option value="folder">서버 폴더</option><option value="git">Git 저장소</option></select></label>
          <label class="setting-field"><span>폴더 또는 저장소 주소</span><input id="plugins-source" required autocomplete="off"></label>
        </div>
        <div class="setting-save" data-save-bar hidden><span>설치할 원본</span><button data-variant="primary" type="submit">플러그인 설치</button></div>
      </form><p id="plugins-status" class="setting-status" role="status"></p><div id="plugins-list"></div>`.replace(/id="/g, 'id="' + prefix);
      const $ = id => root.querySelector("#" + prefix + id);
      const form = $("plugin-install");
      const draft = ui.track(form, {snapshot:() => [$("plugins-source").value]});
      let projectId = null, revision = 0;
      const scope = () => global ? {scope:"global"} : {scope:"project", project_id:projectId};
      function status(message, error = false) {
        $("plugins-status").textContent = message;
        $("plugins-status").dataset.error = String(error);
      }
      function render(plugins) {
        if (!global) window.GPTWorkspace.guide?.("plugins",!plugins.length);
        const list = $("plugins-list");
        list.replaceChildren();
        if (!plugins.length) {
          const empty = document.createElement("p");
          empty.className = "setting-help"; empty.textContent = "설치된 플러그인이 없습니다.";
          list.append(empty);
        }
        for (const plugin of plugins) {
          const card = document.createElement("section"), header = document.createElement("div");
          card.className = "setting-card"; header.className = "setting-heading";
          const title = document.createElement("h4"), version = document.createElement("span");
          title.textContent = plugin.name; version.className = "setting-badge"; version.textContent = plugin.version;
          header.append(title, version);
          const permissions = document.createElement("p");
          permissions.className = "setting-help";
          permissions.textContent = plugin.permissions.length ? "권한 · " + plugin.permissions.join(", ") : "요청 권한 없음";
          const active = document.createElement("label"), toggle = document.createElement("input");
          active.className = "setting-switch-row"; toggle.type = "checkbox"; toggle.setAttribute("role", "switch");
          toggle.checked = plugin.enabled; active.append("플러그인 활성화", toggle);
          toggle.onchange = async () => {
            toggle.disabled = true;
            if (!await mutate({action:"toggle", name:plugin.name, enabled:toggle.checked})) {
              toggle.checked = plugin.enabled; toggle.disabled = false;
            }
          };
          const controls = document.createElement("div"); controls.className = "setting-actions";
          controls.append(ui.button("플러그인 삭제", async () => {
            if (await ui.confirm("플러그인 삭제", plugin.name + " 플러그인을 삭제할까요?")) {
              await mutate({action:"remove", name:plugin.name});
            }
          }, "danger"));
          card.append(header, permissions, active, controls);
          list.append(card);
        }
      }
      async function mutate(values) {
        const id = projectId;
        try {
          const {plugins} = await agent.api("/api/plugins", {...scope(), ...values});
          if (id !== projectId) return false;
          render(plugins); status("저장됨");
          return true;
        } catch (error) { status(error.message, true); return false; }
      }
      form.onsubmit = async event => {
        event.preventDefault();
        const submit = form.querySelector('[type="submit"]');
        submit.disabled = true;
        try {
          if (await mutate({action:"install", source:$("plugins-source").value, source_type:$("plugins-source-type").value})) draft.reset();
        } finally { submit.disabled = false; }
      };
      return {async open(id = null) {
        if (projectId !== id) { projectId = id; draft.reset(); $("plugins-list").replaceChildren(); }
        const ticket = ++revision;
        try {
          const {plugins} = await agent.api("/api/plugins?" + new URLSearchParams(scope()));
          if (ticket === revision) render(plugins);
        } catch (error) { status(error.message, true); }
      }};
    },
  });
})();
