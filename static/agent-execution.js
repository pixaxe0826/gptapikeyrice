"use strict";
(() => {
  const agent=window.GPTAgent, workspace=window.GPTWorkspace, $=id=>document.getElementById(id);
  let selectedCommand=null, project=null;
  function tab(name,label,html){
    const button=document.createElement("button");button.dataset.tab=name;button.textContent=label;$("agent-tabs").append(button);
    const section=document.createElement("section");section.id="agent-"+name;section.className="agent-section";section.hidden=true;section.innerHTML=html;workspace.panel.append(section);
  }
  tab("commands","실행",`<div id="agent-approvals"></div><form id="agent-command-form" class="agent-command-form"><input id="agent-command-input" placeholder="셸 명령" aria-label="실행할 명령"><button type="submit">실행</button></form><div id="agent-command-list"></div><div class="agent-actions"><button id="agent-stop-command">선택 명령 중단</button><button id="agent-command-log">전체 로그</button></div><pre id="agent-command-output" class="agent-log"></pre><details><summary>도구 실행 기록</summary><div id="agent-tool-events"></div></details>`);
  tab("git","Git",`<div class="agent-actions"><button data-git="git_status">상태</button><button data-git="git_diff">변경</button><button data-git="git_log">기록</button><button data-git="git_init">초기화</button></div><div class="agent-git-fields"><input id="agent-git-remote" value="origin" aria-label="Git remote"><input id="agent-git-branch" value="main" aria-label="Git branch"></div><div class="agent-actions"><button data-git="git_fetch">fetch</button><button data-git="git_pull">pull</button><button data-git="git_push">push</button></div><form id="agent-git-clone"><input id="agent-git-url" placeholder="저장소 URL" aria-label="clone 저장소 주소"><button type="submit">clone</button></form><form id="agent-git-commit"><input id="agent-git-message" placeholder="커밋 메시지" required><textarea id="agent-git-paths" rows="2" placeholder="커밋할 파일 경로, 줄마다 하나" required></textarea><button type="submit">commit</button></form><pre id="agent-git-output" class="agent-log"></pre>`);
  const settingsButton=document.createElement("button");settingsButton.className="icon-button";settingsButton.id="agent-project-settings";settingsButton.title="프로젝트 설정";settingsButton.textContent="⚙";$("agent-refresh").before(settingsButton);
  const dialog=document.createElement("dialog");dialog.className="agent-project-dialog";dialog.id="agent-policy-dialog";
  dialog.innerHTML=`<form id="agent-policy-form"><div class="dialog-heading"><h2>프로젝트 설정</h2><button id="agent-policy-close" class="icon-button" type="button">×</button></div><label><input id="agent-policy-commands" type="checkbox"> 로컬 명령 실행</label><label><input id="agent-policy-internet" type="checkbox"> 인터넷 연결</label><label><input id="agent-policy-push" type="checkbox"> Git push 허용</label><label><input id="agent-policy-memory" type="checkbox"> 프로젝트 기억 사용</label><label><input id="agent-policy-auto" type="checkbox"> 긴 작업 자동 계속</label><label><span id="agent-policy-steps-label">작업 점검 간격</span><input id="agent-policy-steps" type="number" min="1" max="100" required></label><label id="agent-policy-total-row">전체 라운드 한도 <input id="agent-policy-total" type="number" min="1" max="1000" required></label><label>명령 실행 환경 <select id="agent-policy-backend"><option value="local">로컬</option><option value="container">컨테이너</option></select></label>
    <p id="agent-policy-isolation" class="field-hint"></p>
    <label>컨테이너 이미지 <input id="agent-policy-image" placeholder="python:3.12-bookworm"></label>
    <label>프로젝트 훅 (JSON)<textarea id="agent-policy-hooks" rows="3"></textarea></label>
    <label><input id="agent-policy-unattended" type="checkbox"> 승인 요청 즉시 거절</label>
    <label>완료 검사 명령 (JSON 배열)<input id="agent-policy-check" placeholder='["python","-m","unittest"]'></label>
    <label>프로젝트 권한 규칙<textarea id="agent-policy-rules" rows="3" placeholder='[{"decision":"ask","tool":"git_push"}]'></textarea></label>
    <label>전역 기본 권한 규칙<textarea id="agent-policy-global" rows="3"></textarea></label>
    <button class="primary-button">저장</button></form>`;document.body.append(dialog);
  settingsButton.onclick=()=>workspace.action(async()=>{
    if(!project)throw new Error("프로젝트를 먼저 연결하세요.");
    for(const [key,id] of [["commands","commands"],["internet","internet"],["git_push","push"],["memory","memory"]])$("agent-policy-"+id).checked=project.config[key];
    $("agent-policy-steps").value=project.config.max_steps;
    $("agent-policy-auto").checked=project.config.auto_continue!==false;
    $("agent-policy-total").value=project.config.max_total_steps??200;
    const [global,backend]=await Promise.all([agent.api("/api/policy"),agent.api("/api/projects/backend?project_id="+project.id)]);
    $("agent-policy-isolation").textContent=[backend.isolation,backend.container_engine,backend.available?"":"실행기 없음"].filter(Boolean).join(" · ");
    $("agent-policy-backend").value=project.config.backend;
    $("agent-policy-image").value=project.config.container_image;
    $("agent-policy-hooks").value=JSON.stringify(project.config.hooks||{},null,2);
    $("agent-policy-global").value=JSON.stringify(global.rules,null,2);
    $("agent-policy-global").dataset.original=$("agent-policy-global").value;
    $("agent-policy-unattended").checked=project.config.unattended;
    $("agent-policy-check").value=JSON.stringify(project.config.check_command||[]);
    $("agent-policy-rules").value=JSON.stringify(project.config.permission_rules||[],null,2);
    limitMode();dialog.showModal();
  });
  function limitMode(){
    const automatic=$("agent-policy-auto").checked;
    $("agent-policy-steps-label").textContent=automatic?"작업 점검 간격":"모델 라운드 한도";
    $("agent-policy-total-row").hidden=!automatic;
    $("agent-policy-total").disabled=!automatic;
  }
  $("agent-policy-auto").onchange=limitMode;
  $("agent-policy-close").onclick=()=>dialog.close();
  $("agent-policy-form").onsubmit=event=>{event.preventDefault();workspace.action(async()=>{
    const global=$("agent-policy-global");
    const globalRules=JSON.parse(global.value||"[]");
    const checkCommand=JSON.parse($("agent-policy-check").value||"[]");
    const projectRules=JSON.parse($("agent-policy-rules").value||"[]");
    const result=await agent.api("/api/projects/config",{unattended:$("agent-policy-unattended").checked,
      check_command:checkCommand,permission_rules:projectRules,backend:$("agent-policy-backend").value,
      container_image:$("agent-policy-image").value.trim(),hooks:JSON.parse($("agent-policy-hooks").value||"{}"),project_id:workspace.projectId,commands:$("agent-policy-commands").checked,internet:$("agent-policy-internet").checked,git_push:$("agent-policy-push").checked,memory:$("agent-policy-memory").checked,max_steps:Number($("agent-policy-steps").value),auto_continue:$("agent-policy-auto").checked,max_total_steps:Number($("agent-policy-total").value)});
    project=result.project;
    if(global.value!==global.dataset.original)await agent.api("/api/policy",{rules:globalRules});
    dialog.close();workspace.refresh();
  });};
  window.addEventListener("gpt-project-selected",event=>{project=event.detail.project;});
  async function commands(){
    if(!workspace.projectId)return;
    const {commands}=await agent.api("/api/commands?project_id="+workspace.projectId);
    const list=$("agent-command-list");list.replaceChildren();
    for(const command of commands){
      const row=document.createElement("button");row.className="agent-file-row";row.textContent=command.status+" · "+command.argv.join(" ").slice(0,130);
      row.onclick=()=>{selectedCommand=command.id;draw(command);};list.append(row);
    }
    if(selectedCommand){const command=commands.find(c=>c.id===selectedCommand);if(command)draw(command);}
  }
  function draw(command){$("agent-command-output").textContent=[command.argv.join(" "),command.cwd,`${command.status} · exit ${command.exit_code??"—"}`,command.stdout,command.stderr,command.note].filter(Boolean).join("\n\n");}
  $("agent-command-form").onsubmit=event=>{event.preventDefault();workspace.action(async()=>{
    if(!workspace.projectId)throw new Error("프로젝트를 먼저 연결하세요.");
    const command=$("agent-command-input").value.trim();if(!command)return;
    const prefix=project?.config.backend==="container"?["bash","-c"]:agent.runtime?.shell_prefix||["powershell.exe","-NoProfile","-NonInteractive","-Command"];
    const result=await agent.api("/api/commands/start",{project_id:workspace.projectId,argv:[...prefix,command],cwd:".",timeout_seconds:120,background:false});
    selectedCommand=result.id;draw(result);await commands();
  });};
  $("agent-stop-command").onclick=()=>workspace.action(async()=>{if(selectedCommand){await agent.api("/api/commands/stop",{command_id:selectedCommand});await commands();}});
  $("agent-command-log").onclick=()=>{if(selectedCommand)window.open("/api/commands/log?id="+selectedCommand,"_blank","noopener");};
  async function git(tool,args={}){
    if(!workspace.projectId)throw new Error("프로젝트를 먼저 연결하세요.");
    const value=tool==="git_status"?await agent.api("/api/git/status?project_id="+workspace.projectId):await agent.api("/api/git",{project_id:workspace.projectId,tool,arguments:args});
    $("agent-git-output").textContent=tool==="git_status"?[value.summary,value.head,value.remotes,value.stderr].filter(Boolean).join("\n"):[value.status,value.stdout,value.stderr].filter(Boolean).join("\n");
    return value;
  }
  $("agent-git").addEventListener("click",event=>{const tool=event.target.closest("[data-git]")?.dataset.git;if(!tool)return;workspace.action(async()=>{
    const args={};if(["git_fetch","git_pull","git_push"].includes(tool)){args.remote=$("agent-git-remote").value;args.branch=$("agent-git-branch").value;}
    if(tool==="git_push")args.expected_head=(await agent.api("/api/git/status?project_id="+workspace.projectId)).head;
    if(tool==="git_diff")args.stat=false;if(tool==="git_init")args.branch=$("agent-git-branch").value;
    await git(tool,args);
  });});
  $("agent-git-commit").onsubmit=event=>{event.preventDefault();workspace.action(()=>git("git_commit",{message:$("agent-git-message").value,paths:$("agent-git-paths").value.split("\n").map(p=>p.trim()).filter(Boolean)}));};
  $("agent-git-clone").onsubmit=event=>{event.preventDefault();workspace.action(async()=>{await git("git_clone",{url:$("agent-git-url").value,directory:"."});await workspace.refresh();});};
  function approval(run,value){
    if(run.chat_id!==workspace.chatId)return;
    const card=document.createElement("div");card.className="agent-approval";card.dataset.approval=value.id;
    if(document.querySelector(`[data-approval="${CSS.escape(value.id)}"]`))return;
    const title=document.createElement("strong");title.textContent="승인 대기 · "+value.tool;card.append(title);
    const detail=document.createElement("pre");detail.textContent=JSON.stringify(value.arguments,null,2);card.append(detail);
    for(const [label,allow,remember] of [["이번만 허용",true,false],["프로젝트에서 허용",true,true],["거절",false,false]]){
      if(remember&&value.tool!=="git_push")continue;
      const button=document.createElement("button");button.textContent=label;button.onclick=()=>workspace.action(async()=>{await agent.api("/api/approvals/"+value.id,{allow,remember});card.remove();});card.append(button);
    }
    $("agent-approvals").append(card);workspace.open(true);workspace.selectTab("commands");
  }
  window.addEventListener("gpt-agent-event",event=>{
    const {run,event:item}=event.detail;if(run.chat_id!==workspace.chatId)return;
    if(item.type==="approval.requested")approval(run,item.data);
    if(item.type==="tool.result"){
      const entry=document.createElement("details"),title=document.createElement("summary"),body=document.createElement("pre");
      title.textContent=item.data.name+" · "+item.data.status;body.textContent=JSON.stringify(item.data.result,null,2).slice(0,16000);entry.append(title,body);$("agent-tool-events").append(entry);
      const links=[...(item.data.result?.sources||[])];if(item.data.result?.url)links.push({url:item.data.result.url,title:item.data.result.title||item.data.name});
      for(const source of links){if(!/^https?:\/\//i.test(source.url)&&!/^\/api\/artifacts\/[a-f0-9-]+$/i.test(source.url))continue;const link=document.createElement('a');link.href=source.url;link.textContent=source.title||source.url;link.target='_blank';link.rel='noopener noreferrer';entry.append(link,document.createElement('br'));}
      while($("agent-tool-events").children.length>60)$("agent-tool-events").firstChild.remove();
    }
  });
  window.addEventListener("gpt-agent-panel-refresh",event=>workspace.action(async()=>{
    if(!event.detail.projectId)return;
    if(event.detail.tab==="commands")await commands();
    if(event.detail.tab==="git")await git("git_status");
  }));
  window.addEventListener("gpt-agent-chat",async event=>{
    $("agent-approvals").replaceChildren();$("agent-tool-events").replaceChildren();selectedCommand=null;$("agent-command-output").textContent="";
    if(event.detail.chatId&&await agent.ready){try{const {run}=await agent.api("/api/runs?chat_id="+event.detail.chatId);for(const value of run?.approvals||[])approval(run,{...value,arguments:JSON.parse(value.args)});}catch{}}
  });
  setInterval(()=>{if(!workspace.panel.hidden&&!$("agent-commands").hidden)commands().catch(()=>{});},1800);
})();
