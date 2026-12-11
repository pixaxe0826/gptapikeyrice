"use strict";
(() => {
  const api = window.GPTAgent.api;
  const listButton = document.getElementById("chat-checkpoints");
  const dialog = document.createElement("dialog");
  dialog.className = "settings-dialog";
  dialog.setAttribute("aria-labelledby", "checkpoint-title");
  dialog.innerHTML = `<div class="dialog-heading"><h2 id="checkpoint-title">대화 체크포인트</h2><button type="button" class="icon-button" aria-label="닫기">×</button></div>
    <p class="field-hint">기록된 파일 쓰기와 패치를 복원합니다. 명령으로 변경한 파일, 설치, 네트워크 요청, push는 되돌리지 않습니다.</p>
    <div class="checkpoint-content"></div><p class="checkpoint-status" role="status"></p>`;
  document.body.append(dialog);
  dialog.querySelector(".icon-button").onclick = () => dialog.close();
  const content = dialog.querySelector(".checkpoint-content");
  const status = dialog.querySelector(".checkpoint-status");
  let current = null, checkpoints = new Map();

  function button(label, action) {
    const element = document.createElement("button");
    element.type = "button";
    element.textContent = label;
    element.onclick = async () => {
      try { await action(); } catch (error) { status.textContent = error.message; }
    };
    return element;
  }

  async function refresh(chatId) {
    if (!chatId) return;
    const result = await api("/api/checkpoints?chat_id=" + encodeURIComponent(chatId));
    if (chatId !== current) return;
    checkpoints = new Map(result.checkpoints.map(item => [item.answer_id, item]));
    for (const element of document.querySelectorAll("[data-checkpoint-answer]")) {
      element.hidden = !checkpoints.has(element.dataset.checkpointAnswer);
    }
    listButton.hidden = !checkpoints.size;
    workspaceList();
  }

  async function preview(item) {
    status.textContent = "";
    content.replaceChildren();
    if (!dialog.open) dialog.showModal();
    if (item.restored_at) { status.textContent = "이미 복원했습니다."; return; }
    const path = "/api/runs/" + encodeURIComponent(item.run_id) + "/checkpoint";
    const response = await api(path);
    for (const file of response.files) {
      const heading = document.createElement("h3");
      heading.textContent = file.path + (file.conflict ? " · 이후 변경됨" : "");
      const diff = document.createElement("pre");
      diff.className = "agent-log";
      diff.textContent = file.diff + (file.truncated ? "\n… (일부 표시)" : "");
      content.append(heading, diff);
    }
    if (!response.can_restore) { status.textContent = "이후 변경된 파일이 있어 되돌릴 수 없습니다."; return; }
    const restore = button("미리 본 변경 되돌리기", async () => {
      restore.disabled = true;
      try {
        const value = await api(path, {preview_token: response.preview_token});
        status.textContent = value.restored.length + "개 파일을 복원했습니다.";
        await refresh(current);
      } catch (error) { status.textContent = error.message; }
    });
    restore.className = "primary-button";
    content.append(restore);
  }

  function workspaceList() {
    const into = document.getElementById("agent-checkpoints");
    if (!into) return;
    const card = document.createElement("div");card.className="setting-card";
    const help = document.createElement("p");help.className="setting-help";
    help.textContent = checkpoints.size ? "파일 변경을 확인하고 필요한 경우 되돌릴 수 있습니다." : "에이전트가 이 대화에서 파일을 수정하면 되돌리기 지점이 여기에 표시됩니다.";
    card.append(help);
    for (const item of checkpoints.values()) {
      const label = new Date(item.created_at).toLocaleString() + " · 파일 " + item.file_count + "개" + (item.restored_at ? " · 복원됨" : "");
      card.append(button(label, () => preview(item)));
    }
    into.replaceChildren(card);
    window.GPTWorkspace.guide?.("checkpoints",!checkpoints.size);
  }
  window.addEventListener("gpt-agent-panel-refresh", event => { if(event.detail.tab==="checkpoints")workspaceList(); });
  listButton.onclick = () => {
    status.textContent = "";
    content.replaceChildren();
    for (const item of checkpoints.values()) {
      const label = new Date(item.created_at).toLocaleString() + " · 파일 " + item.file_count + "개" +
        (item.restored_at ? " · 복원됨" : "");
      content.append(button(label, () => preview(item)));
    }
    dialog.showModal();
  };
  window.GPTCheckpoints = {button: (chatId, answerId) => {
    const element = button("되돌리기", async () => {
      if (chatId !== current) return;
      const item = checkpoints.get(answerId);
      if (item) await preview(item);
    });
    element.dataset.checkpointAnswer = answerId;
    element.hidden = chatId !== current || !checkpoints.has(answerId);
    return element;
  }};
  window.addEventListener("gpt-agent-chat", event => {
    current = event.detail.chatId;
    checkpoints.clear();
    workspaceList();
    listButton.hidden = true;
    refresh(current).catch(() => {});
  });
  window.addEventListener("gpt-agent-event", event => {
    const {run, event:item} = event.detail;
    if (item.type === "settled" && run.chat_id === current) refresh(current).catch(() => {});
  });
})();
