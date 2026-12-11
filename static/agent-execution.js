"use strict";
(() => {
  const agent = window.GPTAgent, workspace = window.GPTWorkspace, ui = window.GPTSettings;
  const $ = id => document.getElementById(id);
  let selectedCommand = null, project = null, gitState = null;
  function tab(name, html) {
    const section = document.createElement("section");
    section.id = "agent-" + name; section.className = "agent-section settings-surface";
    section.hidden = true; section.innerHTML = html; workspace.panel.append(section);
  }
  tab("commands",`<form id="agent-command-form" class="agent-command-form"><input id="agent-command-input" placeholder="셸 명령" aria-label="실행할 명령"><button type="submit">실행</button></form><div id="agent-command-list"></div><div class="agent-actions"><button id="agent-stop-command">선택 명령 중단</button><button id="agent-command-log">전체 로그</button></div><pre id="agent-command-output" class="agent-log"></pre><div id="agent-tool-events"></div>`);
  tab("git",`
    <section class="setting-card">
      <h4>저장소 상태</h4>
      <p id="agent-git-state" class="setting-status" role="status">프로젝트를 선택하면 Git 상태를 표시합니다.</p>
      <div id="agent-git-summary" hidden>
        <dl><dt>브랜치</dt><dd id="agent-git-current"></dd><dt>원격 저장소</dt><dd id="agent-git-remotes"></dd><dt>작업 트리</dt><dd id="agent-git-tree"></dd></dl>
        <pre id="agent-git-working" class="agent-log" hidden></pre>
      </div>
      <div id="agent-git-setup" hidden>
        <div class="setting-actions"><button data-git="git_init">초기화</button></div>
        <form id="agent-git-clone" class="setting-fields-stack"><label class="setting-field">저장소 주소<input type="text" id="agent-git-url" placeholder="https://…" required></label><div class="setting-actions"><button id="agent-git-clone-submit" type="submit">clone</button></div></form>
      </div>
    </section>
    <section class="setting-card" id="agent-git-manual" hidden>
      <button type="button" id="agent-git-direct" aria-expanded="false" aria-controls="agent-git-controls">직접 실행</button>
      <div id="agent-git-controls" hidden>
        <div class="setting-actions"><button data-git="git_status">상태 새로고침</button><button data-git="git_diff">변경</button><button data-git="git_log">기록</button></div>
        <div class="settings-grid">
          <label class="setting-field">원격 이름<input id="agent-git-remote" value="origin"></label>
          <label class="setting-field">대상 브랜치<input id="agent-git-branch" value="main"></label>
        </div>
        <p id="agent-git-remote-note" class="setting-help"></p>
        <div class="setting-actions"><button data-git="git_fetch">가져오기</button><button data-git="git_pull">가져와 통합</button><button data-git="git_push">푸시</button></div>
        <form id="agent-git-commit" class="setting-fields-stack"><label class="setting-field">커밋 메시지<input id="agent-git-message" required></label><label class="setting-field">커밋할 파일 · 한 줄에 하나<textarea id="agent-git-paths" rows="2" required></textarea></label><div class="setting-actions"><button type="submit">커밋</button></div></form>
      </div>
    </section>
    <pre id="agent-git-output" class="agent-log" role="status"></pre>`);

  const tools=$("agent-tool-events");
  const placeholder=document.createElement("div");
  tools.replaceWith(placeholder);
  placeholder.replaceWith(ui.disclosure("도구 실행 기록",tools));
  function shortArgument(value) {
    if (project?.root && value.startsWith(project.root) && /^[\\\\/]|^$/.test(value.slice(project.root.length))) {
      return value.slice(project.root.length).replace(/^[\\\\/]/, "") || ".";
    }
    if (/^(?:\/|[A-Za-z]:[\\\\/])[^\n]*$/.test(value))
      return "…/" + value.split(/[\\\\/]/).filter(Boolean).slice(-2).join("/");
    return project?.root ? value.replaceAll(project.root + "/", "./").replaceAll(project.root + "\\\\", ".\\\\") : value;
  }
  function displayCommand(command) { return command.argv.map(shortArgument).join(" "); }
  const commandLabels = {completed:"완료",failed:"실패",running:"실행 중",prepared:"대기",lost:"기록 유실",timed_out:"시간 초과",cancelled:"중단"};
  function draw(command) {
    $("agent-command-output").textContent = [displayCommand(command), shortArgument(command.cwd),
      `${commandLabels[command.status] || command.status} · 종료 코드 ${command.exit_code ?? "—"}`,
      command.stdout, command.stderr, command.note].filter(Boolean).join("\n\n");
    $("agent-stop-command").disabled = command.finished;
    $("agent-command-log").disabled = false;
  }
  async function commands() {
    const id = workspace.projectId;
    const list = $("agent-command-list");
    if (!id) { list.replaceChildren(); workspace.guide("commands",true); return; }
    const data = await agent.api("/api/commands?project_id=" + encodeURIComponent(id));
    if (id !== workspace.projectId) return;
    workspace.guide("commands",!data.commands.length);
    list.replaceChildren(...data.commands.map(command => {
      const row = ui.button((commandLabels[command.status] || command.status) + " · " + displayCommand(command).slice(0,130), () => {
        selectedCommand = command.id;
        draw(command);
      });
      row.classList.add("agent-file-row");
      return row;
    }));
    const selected = data.commands.find(command => command.id === selectedCommand);
    if (selected) draw(selected);
    else if (!selectedCommand) {
      $("agent-stop-command").disabled = true;
      $("agent-command-log").disabled = true;
    }
  }
  $("agent-command-form").onsubmit = event => {
    event.preventDefault();
    workspace.action(async () => {
      const id = workspace.projectId;
      if (!id) throw Error("작업 공간 상단에서 프로젝트를 선택하세요.");
      const command = $("agent-command-input").value.trim();
      if (!command) return;
      const prefix = ["container","sandbox"].includes(project?.config.backend) ? ["bash","-c"] : agent.runtime?.shell_prefix || ["powershell.exe","-NoProfile","-NonInteractive","-Command"];
      const result = await agent.api("/api/commands/start", {project_id:id,argv:[...prefix,command],cwd:".",timeout_seconds:120,background:false});
      if (id !== workspace.projectId) return;
      selectedCommand = result.id; draw(result); await commands();
    });
  };
  $("agent-stop-command").onclick = () => workspace.action(async () => {
    if (selectedCommand) { await agent.api("/api/commands/stop",{command_id:selectedCommand}); await commands(); }
  });
  $("agent-command-log").onclick = () => { if (selectedCommand) window.open("/api/commands/log?id=" + selectedCommand, "_blank", "noopener"); };

  function gitError(message) {
    if (/not a git repository/i.test(message)) return "이 폴더는 아직 Git 저장소가 아닙니다.";
    if (/authentication failed|could not read Username|Permission denied \(publickey\)/i.test(message)) return "원격 저장소 인증에 실패했습니다. 연결과 권한을 확인하세요.";
    if (/could not resolve|failed to connect/i.test(message)) return "원격 저장소에 연결할 수 없습니다. 주소와 네트워크를 확인하세요.";
    return message.trim().split("\n").map(line => line.replace(/^(fatal|error):\s*/i,"")).filter(Boolean).join("\n");
  }
  function showGit(value) {
    gitState = value;
    const repo = value?.repository, enabled = project?.config.commands !== false;
    $("agent-git-summary").hidden = !repo;
    $("agent-git-setup").hidden = !value || repo || !!value.stderr;
    $("agent-git-manual").hidden = !repo;
    $("agent-git-state").textContent = !workspace.projectId ? "작업 공간 상단에서 프로젝트를 선택하세요."
      : !enabled ? "프로젝트에서 명령 실행이 꺼져 있습니다."
      : value?.stderr ? gitError(value.stderr)
      : value ? repo ? "Git 저장소 연결됨" : "이 폴더는 아직 Git 저장소가 아닙니다. 초기화하거나 저장소를 복제하세요. 원격 작업은 연결 후 사용할 수 있습니다."
      : "Git 상태를 확인하는 중…";
    $("agent-git-clone-submit").disabled = project?.config.internet === false;
    $("agent-git-clone-submit").title = $("agent-git-clone-submit").disabled ? "프로젝트 인터넷 연결이 꺼져 있습니다." : "";
    const reason = !workspace.projectId ? "프로젝트를 선택하세요."
      : !enabled ? "프로젝트에서 명령 실행이 꺼져 있습니다."
      : !value ? "Git 상태를 확인하는 중입니다." : !repo ? "Git 저장소를 먼저 초기화하거나 복제하세요."
      : project?.config.internet === false ? "프로젝트 인터넷 연결이 꺼져 있습니다."
      : !value.remote_names?.includes("origin") ? "GitHub origin을 연결하세요." : "";
    window.dispatchEvent(new CustomEvent("gpt-workspace-git-state",{detail:{reason}}));
    workspace.guide("git",!repo);
    if (!repo) return;
    const changed = (value.summary || "").split("\n").filter(line => line && !line.startsWith("##"));
    $("agent-git-current").textContent = value.branch || (value.head ? "분리된 HEAD · " + value.head.slice(0,7) : "브랜치 없음");
    $("agent-git-remotes").textContent = value.remotes || "연결된 원격 없음";
    $("agent-git-tree").textContent = changed.length ? "변경 " + changed.length + "개" : "변경 없음";
    $("agent-git-working").textContent = changed.join("\n");
    $("agent-git-working").hidden = !changed.length;
    const note = !enabled ? "프로젝트에서 명령 실행이 꺼져 있습니다." : project?.config.internet === false
      ? "프로젝트 인터넷 연결이 꺼져 있습니다." : value.remote_names?.length ? "" : "원격 저장소를 연결한 후 사용할 수 있습니다.";
    $("agent-git-remote-note").textContent = note;
    for (const name of ["git_fetch","git_pull","git_push"]) {
      const button = document.querySelector(`[data-git="${name}"]`);
      button.disabled = !!note; button.title = note;
    }
  }
  async function git(tool, args = {}) {
    const id = workspace.projectId;
    if (!id) { showGit(null); return; }
    if (project?.config.commands === false) { showGit(null); return; }
    if (tool === "git_status") {
      const value = await agent.api("/api/git/status?project_id=" + encodeURIComponent(id));
      if (id === workspace.projectId) showGit(value);
      return;
    }
    try {
      const value = await agent.api("/api/git",{project_id:id,tool,arguments:args});
      if (id !== workspace.projectId) return;
      $("agent-git-output").textContent = [value.stdout,gitError(value.stderr || "")].filter(Boolean).join("\n") || (value.exit_code === 0 ? "완료" : "Git 명령을 완료하지 못했습니다.");
      if (["git_init","git_clone","git_commit","git_pull","git_fetch","git_push"].includes(tool)) await git("git_status");
    } catch (error) {
      if (id === workspace.projectId) $("agent-git-output").textContent = gitError(error.message);
    }
  }
  $("agent-git-direct").onclick = () => {
    const controls = $("agent-git-controls");
    controls.hidden = !controls.hidden;
    $("agent-git-direct").setAttribute("aria-expanded", String(!controls.hidden));
  };
  $("agent-git").addEventListener("click", event => {
    const tool = event.target.closest("[data-git]")?.dataset.git;
    if (!tool) return;
    workspace.action(async () => {
      const args = {};
      if (["git_fetch","git_pull","git_push"].includes(tool)) {
        args.remote = $("agent-git-remote").value;
        args.branch = $("agent-git-branch").value;
      }
      if (tool === "git_push") {
        await git("git_status");
        if (!gitState?.head) throw Error("푸시할 커밋이 없습니다.");
        args.expected_head = gitState.head;
      }
      if (tool === "git_diff") args.stat = false;
      if (tool === "git_init") args.branch = "main";
      await git(tool, args);
    });
  });
  $("agent-git-commit").onsubmit = event => {
    event.preventDefault();
    workspace.action(() => git("git_commit", {message:$("agent-git-message").value, paths:$("agent-git-paths").value.split("\n").map(path => path.trim()).filter(Boolean)}));
  };
  $("agent-git-clone").onsubmit = event => {
    event.preventDefault();
    workspace.action(() => git("git_clone", {url:$("agent-git-url").value, directory:"."}));
  };
  window.addEventListener("gpt-project-selected", event => {
    const next = event.detail.project;
    if (project?.id !== next?.id) {
      selectedCommand = null;
      $("agent-command-output").textContent = "";
      $("agent-git-output").textContent = "";
      project = next;
      showGit(null);
    } else project = next;
  });
  window.addEventListener("gpt-agent-event", event => {
    const {run,event:item} = event.detail;
    if (run.chat_id !== workspace.chatId || item.type !== "tool.result") return;
    const content=document.createElement("div"), body = document.createElement("pre");
    body.textContent = JSON.stringify(item.data.result,null,2).slice(0,16000);
    content.append(body);
    const entry=ui.disclosure(item.data.name+" · "+item.data.status,content);
    $("agent-tool-events").append(entry);
    const links = [...(item.data.result?.sources || [])];
    if (item.data.result?.url) links.push({url:item.data.result.url,title:item.data.result.title || item.data.name});
    for (const source of links) {
      if (!/^https?:\/\//i.test(source.url) && !/^\/api\/artifacts\/[a-f0-9-]+$/i.test(source.url)) continue;
      const link = document.createElement("a");
      link.href = source.url; link.textContent = source.title || source.url; link.target = "_blank"; link.rel = "noopener noreferrer";
      content.append(link,document.createElement("br"));
    }
    while ($("agent-tool-events").children.length > 60) $("agent-tool-events").firstChild.remove();
  });
  window.addEventListener("gpt-agent-panel-refresh", event => workspace.action(async () => {
    if (event.detail.tab === "commands") await commands();
    if (event.detail.tab === "git") await git("git_status");
  }));
  window.addEventListener("gpt-agent-chat", () => {
    $("agent-tool-events").replaceChildren(); selectedCommand = null; $("agent-command-output").textContent = "";
  });
  workspace.openCommand=async id=>{
    if(!id)return;
    selectedCommand=id;
    const value=await agent.api("/api/commands/result?id="+encodeURIComponent(id));
    if(selectedCommand===id&&workspace.tab==="commands")draw(value);
  };
  setInterval(() => { if (!workspace.panel.hidden && !$("agent-commands").hidden) commands().catch(() => {}); },1800);
})();
