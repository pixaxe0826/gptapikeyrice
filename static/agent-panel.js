"use strict";
(() => {
  const agent=window.GPTAgent, $=id=>document.getElementById(id);
  let currentProject=null, chatId=null, selectedTab="overview";
  const automaticLabel="이 대화 전용 폴더 (자동)";
  agent.projectForChat=id=>window.GPTProjects.projectForChat(id);
  const areas={
    results:{label:"결과",views:{files:"파일",changes:"변경",artifacts:"아티팩트",preview:"미리보기",checkpoints:"체크포인트"}},
    execution:{label:"실행",views:{activity:"진행·승인",commands:"명령",git:"Git·PR",automations:"자동화"}},
    project:{label:"프로젝트",views:{overview:"개요",rules:"지침·저장소 규칙",policy:"권한·실행 환경",lsp:"LSP·진단",connections:"MCP·플러그인",memory:"메모리",verification:"검증"}},
  };
  const groupFor=tab=>Object.keys(areas).find(key=>tab in areas[key].views)||"project";
  const panel=document.createElement("aside");
  panel.id="agent-panel"; panel.className="agent-panel settings-surface"; panel.hidden=true;
  panel.setAttribute("aria-label","작업 공간");
  panel.innerHTML=`
    <div id="agent-resize" role="separator" tabindex="0" aria-orientation="vertical" aria-label="작업 공간 너비 조절"></div>
    <div class="agent-heading"><strong>작업 공간</strong><button id="agent-close" class="icon-button" aria-label="작업 공간 닫기">×</button></div>
    <div class="agent-project-row"><select id="agent-project" aria-label="프로젝트"><option value="">이 대화 전용 폴더 (자동)</option></select><button id="agent-new-project" class="icon-button" title="프로젝트 추가">＋</button><button id="agent-refresh" class="icon-button" title="새로고침">↻</button></div>
    <p id="agent-project-help" class="setting-help">공유 프로젝트를 선택하지 않으면 이 대화의 첫 작업에 전용 폴더가 만들어집니다.</p>
    <div class="agent-root"><span id="agent-root"></span><button id="agent-copy-root" type="button" hidden>경로 복사</button></div>
    <nav id="agent-areas" class="agent-areas" aria-label="작업 공간 영역"></nav>
    <nav id="agent-tabs" class="agent-tabs" aria-label="작업 공간 보기"></nav>
    <label class="agent-view-picker"><span class="sr-only">작업 공간 보기</span><select id="agent-view-select"></select></label>
    <nav id="agent-connections-nav" class="agent-connections-nav setting-actions" aria-label="연동 보기" hidden>
      <button data-connection-view="mcp">MCP 서버</button><button data-connection-view="plugins">플러그인</button>
    </nav>
    <div id="agent-alert" class="agent-alert" role="status" hidden></div>
    <section id="agent-overview" class="agent-section"></section>
    <section id="agent-rules" class="agent-section" hidden></section>
    <section id="agent-activity" class="agent-section" hidden><div id="agent-activity-log" class="setting-card"></div><div id="agent-approvals"></div></section>
    <section id="agent-checkpoints" class="agent-section" hidden></section>
    <section id="agent-files" class="agent-section"><div class="agent-actions"><button id="agent-new-file">새 파일</button><button id="agent-upload">업로드</button><button id="agent-download-project">ZIP</button></div><input id="agent-upload-input" type="file" multiple hidden><div id="agent-file-tree" class="agent-file-tree"></div><div id="agent-editor-wrap" hidden><div class="agent-editor-heading"><strong id="agent-file-name"></strong><span id="agent-editor-dirty" class="setting-badge" hidden>미저장</span><span id="agent-editor-language" class="setting-badge"></span></div>
      <div class="setting-actions editor-actions"><button id="agent-save-file" data-variant="primary">저장</button><button id="agent-editor-search">찾기·바꾸기</button><button id="agent-editor-format" disabled>정리</button><button id="agent-download-file">다운로드</button></div>
      <p id="agent-editor-status" class="setting-status" role="status"></p><div id="agent-editor"></div>
      <section class="setting-card editor-problems"><h4>문제</h4><p id="agent-editor-checkers" class="setting-help" role="status"></p><ul id="agent-editor-problems" class="setting-list"></ul></section></div></section>
    <section id="agent-changes" class="agent-section" hidden><div id="agent-change-list"></div><pre id="agent-diff"></pre></section>
    <section id="agent-artifacts" class="agent-section" hidden></section>
    <section id="agent-automations" class="agent-section" hidden></section>
    <section id="agent-lsp" class="agent-section" hidden></section>
  `;
  document.body.append(panel);
  let width=460;
  try{width=Number(localStorage.getItem("gpt-local.workspace-width"))||width;}catch{}
  const grip=$("agent-resize");
  let drag=null;
  function resize(value, save=false){
    const min=336,max=Math.max(min,Math.min(720,window.innerWidth-745));
    const resolved=Math.round(Math.max(min,Math.min(max,value)));
    document.documentElement.style.setProperty("--workspace-width",resolved+"px");
    grip.setAttribute("aria-valuenow",String(resolved));grip.setAttribute("aria-valuemin",String(min));grip.setAttribute("aria-valuemax",String(max));
    if(save){width=resolved;try{localStorage.setItem("gpt-local.workspace-width",String(width));}catch{}}
  }
  grip.onpointerdown=event=>{
    if(event.button!==0)return;
    drag={pointer:event.pointerId,start:event.clientX,width:panel.offsetWidth};
    grip.setPointerCapture(event.pointerId);
    document.body.classList.add("workspace-resizing");
  };
  grip.onpointermove=event=>{if(drag?.pointer===event.pointerId)resize(drag.width+drag.start-event.clientX,true);};
  grip.onlostpointercapture=()=>{drag=null;document.body.classList.remove("workspace-resizing");};
  grip.onkeydown=event=>{
    const current=panel.offsetWidth;
    const target={ArrowLeft:current+24,ArrowRight:current-24,Home:336,End:720}[event.key];
    if(target===undefined)return;
    event.preventDefault();resize(target,true);
  };
  window.addEventListener("resize",()=>resize(width));
  resize(width);
  const button=document.createElement("button");button.className="agent-open-button";button.id="agent-open";button.textContent="작업 공간";button.hidden=true;
  document.querySelector(".topbar-right").prepend(button);
  function shortPath(project){
    if(!project)return "";
    if(project.config?.managed)return project.listed?"프로젝트 전용 폴더":"이 대화 전용 폴더";
    const parts=project.root.split(/[\\/]/).filter(Boolean);
    return parts.length>2?"…/"+parts.slice(-2).join("/"):project.root;
  }
  function showRoot(project){
    $("agent-root").textContent=shortPath(project);
    $("agent-root").title=project?.root||"";
    $("agent-copy-root").hidden=!project;
    $("agent-copy-root").onclick=()=>action(async()=>{
      await navigator.clipboard.writeText(project.root);
      notice("작업 폴더 경로를 복사했습니다.");
    });
  }
  function notice(text){$("agent-alert").textContent=text;$("agent-alert").hidden=!text;}
  async function action(work){try{notice("");return await work();}catch(error){notice(error.message);return null;}}
  function open(value=true,refreshPanel=true,confirmed=false){
    if(!value&&!panel.hidden&&selectedTab==="files"&&!confirmed&&window.GPTFileEditor?.dirty())
      return window.GPTFileEditor.leave().then(ok=>ok?open(false,refreshPanel,true):false);
    panel.hidden=!value;document.body.classList.toggle("agent-panel-open",value);if(value&&refreshPanel)return refresh();}
  button.onclick=()=>open(panel.hidden);$("agent-close").onclick=()=>open(false);
  $("agent-refresh").onclick=()=>refresh();
  $("agent-new-project").onclick=()=>window.GPTProjects.openSettings();
  $("agent-project").onchange=()=>action(async()=>{
    const chosen=$("agent-project").value||null, chat=chatId;
    if(window.GPTFileEditor?.dirty()&&!await window.GPTFileEditor.leave()){
      await projects();return;
    }
    if(chat){
      try{const project=await window.GPTProjects.assign(chat,chosen);if(chatId===chat)setViewProject(project.id);}
      finally{if(chatId===chat)await refresh();}
    } else window.GPTProjects.choose(chosen);
  });
  async function projects(){
    const active=chatId, controller=window.GPTProjects;
    await controller.refresh();
    if(chatId!==active)return;
    if(active)currentProject=controller.projectForChat(active);
    const project=controller.get(currentProject);
    const list=controller.listedProjects;
    $("agent-project").replaceChildren(new Option(automaticLabel,""),
      ...list.map(item=>new Option(item.name,item.id)));
    $("agent-project").value=list.some(item=>item.id===currentProject)?currentProject:"";
    $("agent-project-help").hidden=$("agent-project").value!=="";
    showRoot(project);
    window.dispatchEvent(new CustomEvent("gpt-project-selected",{detail:{project:project||null}}));
  }
  async function files(cursor=null){
    const tree=$("agent-file-tree");if(!cursor)tree.replaceChildren();
    if(!currentProject){window.GPTWorkspace.guide?.("files",true);return;}
    const projectId=currentProject;
    const {files,next_cursor}=await agent.api("/api/files?project_id="+projectId+(cursor?"&cursor="+encodeURIComponent(cursor):""));
    if(projectId!==currentProject)return;
    if(!cursor)window.GPTWorkspace.guide?.("files",!files.length);
    for(const file of files){
      const row=document.createElement("button");row.className="agent-file-row";
      row.textContent=(file.type==="directory"?"▸ ":"")+file.path;row.title=file.path;
      if(file.type==="directory")row.disabled=true;else row.onclick=()=>action(()=>readFile(file.path));
      tree.append(row);
    }
    if(next_cursor){const more=document.createElement('button');more.textContent='더 보기';more.onclick=()=>action(async()=>{more.remove();await files(next_cursor);});tree.append(more);}
  }
  function readFile(path){
    return window.GPTFileEditor.open(currentProject,path);
  }
  $("agent-new-file").onclick=()=>action(async()=>{
    if(!currentProject){notice("작업 공간 상단에서 프로젝트를 선택하거나 ＋로 만드세요.");return;}
    const path=prompt("새 파일 경로");
    if(path)await window.GPTFileEditor.open(currentProject,path,true);
  });
  $("agent-upload").onclick=()=>{if(currentProject)$("agent-upload-input").click();else notice("작업 공간 상단에서 프로젝트를 선택하거나 ＋로 만드세요.");};
  async function uploadFiles(files){return action(async()=>{
    if(!currentProject)throw new Error('작업 공간 상단에서 프로젝트를 선택하거나 ＋로 만드세요.');
    const projectId=currentProject;
    for(const file of files){
      if(file.size>4000000)throw new Error("파일당 업로드 한도는 4 MB입니다.");
      const data=await new Promise((resolve,reject)=>{const r=new FileReader();r.onload=()=>resolve(r.result.split(",")[1]);r.onerror=reject;r.readAsDataURL(file);});
      await agent.api("/api/files/upload",{project_id:projectId,path:file.name,data,expected_hash:null});
    }
    if(projectId===currentProject)await refresh();
  });}
  $("agent-upload-input").onchange=async event=>{await uploadFiles(event.target.files);event.target.value="";};
  $("agent-files").ondragover=event=>{if(event.dataTransfer.types.includes('Files')){event.preventDefault();event.stopPropagation();}};
  $("agent-files").ondrop=event=>{if(event.dataTransfer.files.length){event.preventDefault();event.stopPropagation();uploadFiles(event.dataTransfer.files);}};
  $("agent-download-project").onclick=()=>{if(currentProject)location.href="/api/projects/download?project_id="+currentProject;};
  async function changes(){
    const list=$("agent-change-list");list.replaceChildren();$("agent-diff").textContent="";
    if(!currentProject){window.GPTWorkspace.guide?.("changes",true);return;}
    const projectId=currentProject;
    const data=await agent.api("/api/files/changes?project_id="+projectId);
    if(projectId!==currentProject)return;
    window.GPTWorkspace.guide?.("changes",!data.changes.length);
    for(const change of data.changes){
      const row=document.createElement("button");row.className="agent-file-row";row.textContent=change.path+" · "+(window.GPTProjects?.chatTitle(change.chat_id)||(change.chat_id?'다른 채팅':'직접 편집'))+" · "+new Date(change.created_at).toLocaleTimeString();
      row.onclick=()=>action(()=>showDiff(change.id));list.append(row);
    }
  }
  async function showDiff(id){
    const project=currentProject;
    const data=await agent.api("/api/files/diff?id="+encodeURIComponent(id));
    if(project!==currentProject||selectedTab!=="changes")return;
    $("agent-diff").textContent=data.diff;
    window.GPTDiffReview?.openChange?.(id);
    $("agent-diff").scrollIntoView({block:"nearest"});
  }
  const connectionTabs=new Set(["mcp","plugins"]);
  const areaTabs=$("agent-areas"), views=$("agent-tabs"), picker=$("agent-view-select");
  let currentArea=null, connection="mcp";
  function renderNavigation(area, key){
    if(currentArea!==area){
      views.replaceChildren();
      picker.replaceChildren();
      for(const [name,label] of Object.entries(areas[area].views)){
        const button=document.createElement("button");button.type="button";button.dataset.tab=name;button.textContent=label;
        views.append(button);picker.add(new Option(label,name));
      }
      currentArea=area;
    }
    for(const button of areaTabs.children)button.setAttribute("aria-current",String(button.dataset.workspaceArea===area));
    for(const button of views.children)button.setAttribute("aria-current",String(button.dataset.tab===key));
    picker.value=key;
    $("agent-connections-nav").hidden=key!=="connections";
    for(const button of $("agent-connections-nav").children)
      button.setAttribute("aria-current",String(button.dataset.connectionView===connection));
  }
  function selectTab(tab, refreshPanel=true, confirmed=false){
    if(!panel.hidden&&selectedTab==="files"&&tab!=="files"&&!confirmed&&window.GPTFileEditor?.dirty()){
      picker.value="files";
      return window.GPTFileEditor.leave().then(ok=>ok?selectTab(tab,refreshPanel,true):false);
    }
    if(tab==="connections")tab=connection;
    if(connectionTabs.has(tab))connection=tab;
    const key=connectionTabs.has(tab)?"connections":tab;
    const area=groupFor(key);
    if(!(key in areas[area].views))return;
    selectedTab=tab;
    renderNavigation(area,key);
    panel.querySelectorAll(".agent-section").forEach(section=>{section.hidden=section.id!=="agent-"+tab;});
    if(refreshPanel)return refresh();
  }
  for(const [area,config] of Object.entries(areas)){
    const button=document.createElement("button");button.type="button";button.dataset.workspaceArea=area;
    button.textContent=config.label;
    button.onclick=()=>selectTab(Object.keys(config.views)[0]);
    areaTabs.append(button);
  }
  views.onclick=event=>{const name=event.target.closest("[data-tab]")?.dataset.tab;if(name)selectTab(name);};
  picker.onchange=()=>selectTab(picker.value);
  $("agent-connections-nav").onclick=event=>{const tab=event.target.closest("[data-connection-view]")?.dataset.connectionView;if(tab)selectTab(tab);};
  selectTab("overview",false);
  async function refresh(){return action(async()=>{await projects();if(selectedTab==="files")await files();if(selectedTab==="changes")await changes();window.dispatchEvent(new CustomEvent("gpt-agent-panel-refresh",{detail:{projectId:currentProject,tab:selectedTab}}));});}
  function setViewProject(projectId){
    if(currentProject!==projectId)window.GPTFileEditor?.showProject(projectId);
    currentProject=projectId;
    if(!panel.hidden)refresh();
  }
  window.GPTWorkspace={get projectId(){return currentProject;},get chatId(){return chatId;},get tab(){return selectedTab;},panel,notice,action,refresh,selectTab,open,setViewProject,shortPath,readFile,showDiff,automaticLabel};
  panel.addEventListener("keydown",event=>{
    if(event.key==="Escape"&&!event.defaultPrevented){
      event.preventDefault();
      Promise.resolve(open(false)).then(ok=>{if(ok!==false)button.focus();});
    }
  });
  window.addEventListener("gpt-agent-chat",event=>{
    chatId=event.detail.chatId;
    const next=window.GPTProjects.projectForChat(chatId);
    setViewProject(next);
  });
  window.addEventListener("gpt-projects-changed",()=>{
    if(chatId||!currentProject)setViewProject(window.GPTProjects.projectForChat(chatId));
  });
  window.addEventListener("gpt-agent-run-started",event=>{
    const {run}=event.detail;if(run.project_id&&run.chat_id===chatId)setViewProject(run.project_id);
  });
  window.addEventListener("gpt-agent-event",event=>{
    const {run,event:item}=event.detail;
    if(run.chat_id!==chatId)return;
    if(run.project_id&&!currentProject)currentProject=run.project_id;
    if(!panel.hidden&&(item.type==="settled"||(item.type==="tool.result"&&["write_file","apply_patch"].includes(item.data.name))))refresh();
  });
  agent.ready.then(enabled=>{button.hidden=!enabled;if(enabled)projects().catch(()=>{});});
})();
