"use strict";
(() => {
  const agent=window.GPTAgent, $=id=>document.getElementById(id);
  let currentProject=null, chatId=null, openedFile=null, selectedTab="overview", pendingProject=null;
  let mapping={};
  try { mapping=JSON.parse(localStorage.getItem("gpt-local.projects.v1")||"{}"); } catch { mapping={}; }
  const remember=()=>{try{localStorage.setItem("gpt-local.projects.v1",JSON.stringify(mapping));}catch{}};
  agent.projectForChat=id=>window.GPTProjects?window.GPTProjects.projectForChat(id):(mapping[id]||(!id?pendingProject:null)||null);
  const areas={
    results:{label:"결과",views:{files:"파일",changes:"변경",preview:"미리보기",checkpoints:"체크포인트"}},
    execution:{label:"실행",views:{activity:"진행·승인",commands:"명령",git:"Git·PR"}},
    project:{label:"프로젝트",views:{overview:"개요",rules:"지침·저장소 규칙",policy:"권한·실행 환경",connections:"MCP·플러그인",memory:"메모리",verification:"검증"}},
  };
  const groupFor=tab=>Object.keys(areas).find(key=>tab in areas[key].views)||"project";
  const panel=document.createElement("aside");
  panel.id="agent-panel"; panel.className="agent-panel settings-surface"; panel.hidden=true;
  panel.setAttribute("aria-label","작업 공간");
  panel.innerHTML=`
    <div id="agent-resize" role="separator" tabindex="0" aria-orientation="vertical" aria-label="작업 공간 너비 조절"></div>
    <div class="agent-heading"><strong>작업 공간</strong><button id="agent-close" class="icon-button" aria-label="작업 공간 닫기">×</button></div>
    <div class="agent-project-row"><select id="agent-project" aria-label="프로젝트"><option value="">대화별 자동 생성</option></select><button id="agent-new-project" class="icon-button" title="프로젝트 추가">＋</button><button id="agent-refresh" class="icon-button" title="새로고침">↻</button></div>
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
    <section id="agent-files" class="agent-section"><div class="agent-actions"><button id="agent-new-file">새 파일</button><button id="agent-upload">업로드</button><button id="agent-download-project">ZIP</button></div><input id="agent-upload-input" type="file" multiple hidden><div id="agent-file-tree" class="agent-file-tree"></div><div id="agent-editor-wrap" hidden><div class="agent-editor-heading"><strong id="agent-file-name"></strong><button id="agent-save-file">저장</button><button id="agent-download-file">다운로드</button></div><textarea id="agent-editor" spellcheck="false" aria-label="파일 편집기"></textarea></div></section>
    <section id="agent-changes" class="agent-section" hidden><div id="agent-change-list"></div><pre id="agent-diff"></pre></section>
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
  const dialog=document.createElement("dialog");dialog.id="agent-project-dialog";dialog.className="agent-project-dialog";
  dialog.innerHTML=`<form id="agent-project-form"><div class="dialog-heading"><h2>프로젝트</h2><button id="agent-project-close" class="icon-button" type="button">×</button></div><label for="agent-project-name">이름</label><input id="agent-project-name" required maxlength="120" placeholder="새 프로젝트"><label for="agent-project-root">기존 폴더</label><input id="agent-project-root" placeholder="비우면 새 작업 폴더 생성" autocomplete="off"><button class="primary-button" type="submit">연결</button></form>`;
  document.body.append(dialog);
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
  function open(value=true,refreshPanel=true){panel.hidden=!value;document.body.classList.toggle("agent-panel-open",value);if(value&&refreshPanel)return refresh();}
  button.onclick=()=>open(panel.hidden);$("agent-close").onclick=()=>open(false);
  $("agent-refresh").onclick=()=>refresh();
  $("agent-new-project").onclick=()=>window.GPTProjects?window.GPTProjects.openSettings():dialog.showModal();$("agent-project-close").onclick=()=>dialog.close();
  $("agent-project-form").onsubmit=event=>{event.preventDefault();action(async()=>{
    const {project}=await agent.api("/api/projects",{name:$("agent-project-name").value,root:$("agent-project-root").value||null});
    if(chatId){mapping[chatId]=project.id;remember();}else pendingProject=project.id;
    currentProject=project.id;dialog.close();await projects();await refresh();
  });};
  $("agent-project").onchange=()=>action(async()=>{
    const chosen=$("agent-project").value||null;
    if(window.GPTProjects&&chatId){const project=await window.GPTProjects.assign(chatId,chosen);setViewProject(project.id);}
    else setViewProject(chosen);
    await refresh();
  });
  async function projects(){
    const targetChat=chatId,targetProject=currentProject;
    const data=await agent.api("/api/projects"+(targetChat?"?chat_id="+encodeURIComponent(targetChat):""));
    if(chatId!==targetChat||currentProject!==targetProject)return;
    if(window.GPTProjects)window.GPTProjects.ingest(data);
    if(chatId)currentProject=data.selected_project||window.GPTProjects?.projectForChat(chatId)||null;
    else if(!currentProject)currentProject=window.GPTProjects?.selectedProject||null;
    $("agent-project").replaceChildren(new Option("대화별 자동 생성",""),...data.projects.map(p=>new Option(p.name,p.id)));
    $("agent-project").value=currentProject||"";
    const project=data.projects.find(p=>p.id===currentProject);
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
  async function readFile(path){
    const projectId=currentProject;
    const file=await agent.api(`/api/files/read?project_id=${projectId}&path=${encodeURIComponent(path)}&limit=2000`);
    if(projectId!==currentProject)return;
    openedFile=file;$("agent-file-name").textContent=path;$("agent-editor").value=file.content;
    $("agent-editor-wrap").hidden=false;$("agent-save-file").disabled=file.truncated||file.redacted;
    if(file.redacted)notice("비밀값을 가린 읽기 전용 보기입니다.");
    if(file.truncated)notice("일부 내용만 표시 중입니다. 전체 파일은 다운로드할 수 있습니다.");
  }
  $("agent-new-file").onclick=()=>{
    if(!currentProject){notice("작업 공간 상단에서 프로젝트를 선택하거나 ＋로 만드세요.");return;}
    const path=prompt("새 파일 경로");if(!path)return;
    openedFile={path,content_hash:null};$("agent-file-name").textContent=path;$("agent-editor").value="";$("agent-editor-wrap").hidden=false;$("agent-save-file").disabled=false;
  };
  $("agent-save-file").onclick=()=>action(async()=>{
    if(!openedFile)return;
    const projectId=currentProject,file=openedFile;
    const value=await agent.api("/api/files/write",{project_id:projectId,path:file.path,content:$("agent-editor").value,expected_hash:file.content_hash});
    if(projectId!==currentProject||openedFile!==file)return;
    file.content_hash=value.content_hash;notice("저장됨");await files();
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
  $("agent-download-file").onclick=()=>{if(openedFile)location.href=`/api/files/download?project_id=${currentProject}&path=${encodeURIComponent(openedFile.path)}`;};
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
  function selectTab(tab, refreshPanel=true){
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
    if(currentProject!==projectId){openedFile=null;$("agent-editor-wrap").hidden=true;}
    currentProject=projectId;if(!chatId)pendingProject=projectId;
    if(!panel.hidden)refresh();
  }
  window.GPTWorkspace={get projectId(){return currentProject;},get chatId(){return chatId;},get tab(){return selectedTab;},panel,notice,action,refresh,selectTab,open,setViewProject,shortPath,readFile,showDiff};
  panel.addEventListener("keydown",event=>{
    if(event.key==="Escape"&&!event.defaultPrevented){event.preventDefault();open(false);button.focus();}
  });
  window.addEventListener("gpt-agent-chat",event=>{
    chatId=event.detail.chatId;
    const next=window.GPTProjects?window.GPTProjects.projectForChat(chatId):(chatId?(mapping[chatId]||null):pendingProject);
    setViewProject(next);
  });
  window.addEventListener('gpt-projects-changed',()=>setViewProject(window.GPTProjects.projectForChat(chatId)));
  window.addEventListener("gpt-agent-run-started",event=>{
    const {run}=event.detail;if(run.project_id){mapping[run.chat_id]=run.project_id;remember();if(run.chat_id===chatId){currentProject=run.project_id;if(!panel.hidden)refresh();}}
  });
  window.addEventListener("gpt-agent-event",event=>{
    const {run,event:item}=event.detail;
    if(run.chat_id!==chatId)return;
    if(run.project_id&&!currentProject){currentProject=run.project_id;mapping[chatId]=currentProject;remember();}
    if(!panel.hidden&&(item.type==="settled"||(item.type==="tool.result"&&["write_file","apply_patch"].includes(item.data.name))))refresh();
  });
  agent.ready.then(enabled=>{button.hidden=!enabled;if(enabled)projects().catch(()=>{});});
})();
