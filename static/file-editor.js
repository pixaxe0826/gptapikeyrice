"use strict";
(() => {
  const workspace=window.GPTWorkspace, ui=window.GPTSettings, api=window.GPTAgent.api;
  const $=id=>document.getElementById(id);
  const host=$("agent-editor"), wrap=$("agent-editor-wrap"), status=$("agent-editor-status");
  const problemNote=$("agent-editor-checkers"), problems=$("agent-editor-problems");
  const saveButton=$("agent-save-file"), formatButton=$("agent-editor-format");
  const drafts=new Map();
  const prettierParsers={
    ".js":"babel",".jsx":"babel",".mjs":"babel",".cjs":"babel",
    ".ts":"typescript",".tsx":"typescript",".mts":"typescript",".cts":"typescript",
    ".json":"json",".html":"html",".htm":"html",".css":"css",".scss":"scss",".less":"less",
    ".md":"markdown",".markdown":"markdown",".yaml":"yaml",".yml":"yaml",
  };
  let current=null, surface=null, library=null, prettierLibrary=null, version=0, lintVersion=0, timer=null;
  const dirty=(draft=current)=>!!draft&&!draft.readOnly&&(draft.isNew||draft.text!==draft.base);

  const dialog=document.createElement("dialog");
  dialog.id="editor-diff-dialog";
  dialog.className="settings-dialog settings-surface";
  dialog.setAttribute("aria-labelledby","editor-diff-title");
  dialog.innerHTML=`<div class="dialog-heading"><h2 id="editor-diff-title"></h2></div>
    <p id="editor-diff-note" class="setting-help"></p><pre id="editor-diff" class="agent-log"></pre>
    <div id="editor-diff-actions" class="setting-actions"></div>`;
  document.body.append(dialog);

  function report(text,error=false){
    status.textContent=text;
    status.dataset.error=String(error);
  }
  function controls(){
    $("agent-editor-dirty").hidden=!dirty();
    saveButton.disabled=!surface||!dirty()||current.saving;
    formatButton.disabled=!surface||current.readOnly||!current.formatter||current.formatting||current.saving;
    formatButton.title=current?.formatter||"이 파일에 사용할 수 있는 정리 도구가 없습니다.";
    $("agent-download-file").disabled=!current||current.isNew;
    $("agent-editor-search").disabled=!surface;
  }
  function payload(draft,text=draft.text){
    return {project_id:draft.project,path:draft.path,content:text};
  }
  const inspect=(op,draft,text)=>api("/api/files/editor/"+op,payload(draft,text));
  function readiness(draft,data){
    if(!draft.parser)draft.formatter=data.formatter;
    const names=data.checkers.length ? data.checkers.join(", ") : "사용 가능한 검사 도구 없음";
    problemNote.textContent=names+" · "+(data.diagnostics.length?"문제 "+data.diagnostics.length+"개":"문제가 발견되지 않았습니다.");
    if(!data.checkers.length)problemNote.textContent=names;
    surface.diagnostics(data.diagnostics);
    problems.replaceChildren(...data.diagnostics.map(item=>{
      const li=document.createElement("li");
      const level=item.severity==="error"?"오류":"경고";
      li.append(ui.button(`${item.line}:${item.column} · ${level} · ${item.message}`,()=>surface?.jump(item.line,item.column)));
      return li;
    }));
    controls();
  }
  async function lint(){
    const draft=current;
    if(!surface||!draft||draft.readOnly)return;
    const ticket=++lintVersion,text=draft.text;
    try{
      const data=await inspect("check",draft,text);
      if(ticket===lintVersion&&current===draft&&draft.text===text)readiness(draft,data);
    }catch(error){
      if(ticket!==lintVersion||current!==draft||draft.text!==text)return;
      problemNote.textContent=error.message;controls();
    }
  }
  function queueLint(){
    ++lintVersion;
    clearTimeout(timer);
    if(!current?.readOnly)timer=setTimeout(lint,725);
  }
  function viewDiff(title,text,note,label,apply){
    if(dialog.open)return;
    $("editor-diff-title").textContent=title;
    $("editor-diff").textContent=text||"표시할 텍스트 차이가 없습니다.";
    $("editor-diff-note").textContent=note;
    const cancel=ui.button("계속 편집",()=>dialog.close());
    const actions=$("editor-diff-actions");
    actions.replaceChildren(cancel);
    if(apply)actions.append(ui.button(label,()=>{
      dialog.close();workspace.action(apply);
    },"primary"));
    dialog.showModal();cancel.focus();
  }
  async function conflict(draft){
    report("저장 충돌 · 디스크의 파일이 변경됐습니다. 편집 내용은 보관 중입니다.",true);
    const text=draft.text;
    let data;
    try{data=await inspect("compare",draft,text);}
    catch(error){
      if(current===draft)report("저장 충돌 · "+error.message,true);
      return;
    }
    if(current!==draft||draft.text!==text)return;
    const disk=data.disk;
    const reason=!disk?"디스크에서 파일이 삭제됐습니다.":disk.truncated||disk.redacted
      ?"디스크의 내용 일부를 생략하거나 가렸습니다. 최신 파일은 읽기 전용으로 열립니다.":"디스크 버전을 열면 편집기의 미저장 변경을 버립니다.";
    viewDiff("디스크 파일과 저장 충돌",data.diff,reason,"디스크 버전 열기",
      disk?()=>open(draft.project,draft.path,false,true):null);
  }
  async function save(){
    const draft=current;
    if(!draft||!dirty()||draft.saving||!surface)return;
    const text=draft.text;
    draft.saving=true;controls();report("저장 중…");
    try{
      const result=await api("/api/files/write",{...payload(draft,text),expected_hash:draft.hash});
      draft.hash=result.content_hash;draft.base=text;draft.isNew=false;
      if(current!==draft)return;
      report(dirty(draft)?"파일을 저장했습니다. 이후 편집은 미저장 상태입니다.":"저장됨");
      clearTimeout(timer);
      lint();
      workspace.refresh();
    }catch(error){
      if(current!==draft)return;
      if(error.status===409)await conflict(draft);
      else report(error.message,true);
    }finally{
      draft.saving=false;
      if(current===draft)controls();
    }
  }
  async function formatBrowser(draft,text){
    prettierLibrary ||= import("/static/vendor/prettier.js");
    let module;
    try{module=await prettierLibrary;}
    catch{
      prettierLibrary=null;
      throw Error("브라우저 정리 도구를 불러오지 못했습니다.");
    }
    return module.formatEditor(text,draft.parser,draft.path);
  }
  async function format(){
    const draft=current;
    if(!draft?.formatter||draft.readOnly||draft.formatting||draft.saving)return;
    const text=draft.text;
    draft.formatting=true;controls();report("정리 미리보기 준비 중…");
    try{
      const data=draft.parser?await formatBrowser(draft,text):await inspect("format",draft,text);
      if(current!==draft||draft.text!==text)return;
      if(data.content===text){report("정리할 변경 사항이 없습니다.");return;}
      report(data.formatter+" · 정리 미리보기");
      viewDiff("정리 미리보기",data.diff,"적용하면 편집기에서 내용을 확인하고 별도로 저장할 수 있습니다.","정리 적용",()=>{
        if(current===draft&&draft.text===text){
          surface.replace(data.content);surface.focus();report("정리를 적용했습니다. 저장하면 디스크에 반영됩니다.");
        }
      });
    }catch(error){if(current===draft)report(error.message,true);}
    finally{draft.formatting=false;if(current===draft)controls();}
  }
  async function display(draft, focus=false){
    const ticket=++version;
    ++lintVersion;
    clearTimeout(timer);
    if(surface){surface.destroy();surface=null;}
    current=draft;
    wrap.hidden=!draft;
    if(!draft)return;
    host.replaceChildren();
    problems.replaceChildren();
    $("agent-file-name").textContent=draft.path;
    $("agent-file-name").title=draft.path;
    $("agent-editor-language").textContent="";
    problemNote.textContent=draft.readOnly?"읽기 전용 파일입니다.":"검사 준비 중…";
    report(draft.reason || (dirty(draft)?"이전에 편집한 미저장 내용입니다.":""));
    controls();
    try{
      library ||= import("/static/vendor/codemirror.js");
      const editor=await library;
      if(ticket!==version||current!==draft)return;
      surface=editor.mount({parent:host,path:draft.path,content:draft.text,readOnly:draft.readOnly,save,
        onChange(text){
          if(current!==draft)return;
          draft.text=text;
          report("");
          controls();
          problems.replaceChildren();
          queueMicrotask(()=>{if(current===draft)surface?.diagnostics([]);});
          problemNote.textContent="편집 내용을 검사할 예정입니다.";
          queueLint();
        },
      });
      $("agent-editor-language").textContent=surface.language;
      draft.text=surface.content();
      if(!dirty(draft))draft.base=draft.text;
      controls();
      if(focus)surface.focus();
      lint();
    }catch(error){
      library=null;
      if(ticket===version)report("편집기를 불러오지 못했습니다. 파일을 다시 여세요.",true);
    }
  }
  let opens=0;
  async function open(project,path,isNew=false,discard=false){
    if(!project)throw Error("프로젝트를 먼저 선택하세요.");
    const previous=current;
    if(previous?.project===project&&previous.path===path&&!discard&&!isNew&&surface){surface.focus();return;}
    if(dirty(previous)&&!discard&&!await ui.confirm("저장하지 않은 변경","이 파일의 미저장 변경을 버리고 다른 파일을 열까요?","변경 버리고 열기"))
      return;
    const ticket=++opens;
    const query=new URLSearchParams({project_id:project,path,limit:"2000"});
    const file=isNew?{path,content:"",content_hash:null}:await api("/api/files/read?"+query);
    if(ticket!==opens||workspace.projectId!==project)return;
    const reasons=[];
    if(file.truncated)reasons.push("일부만 표시됩니다. 전체 파일은 다운로드할 수 있습니다.");
    if(file.redacted)reasons.push("비밀값을 가렸습니다.");
    const text=file.content.replace(/\r\n?/g,"\n");
    const suffix=file.path.toLowerCase().match(/\.[a-z]+$/)?.[0];
    const parser=prettierParsers[suffix];
    const formatter=parser?"prettier":([".py",".pyw",".pyi"].includes(suffix)?"ruff format":null);
    const draft={project,path:file.path,text,base:text,isNew,hash:file.content_hash,parser,formatter,
      readOnly:reasons.length>0,reason:reasons.length?"읽기 전용 · "+reasons.join(" "):""};
    drafts.set(project,draft);
    await display(draft,true);
  }
  function showProject(project){
    ++opens;
    const previous=current;
    if(previous&&dirty(previous))workspace.notice("이전 파일의 미저장 내용을 임시 보관했습니다.");
    if(previous&&!dirty(previous))drafts.delete(previous.project);
    display(drafts.get(project)||null);
  }
  window.GPTFileEditor={
    open,showProject,dirty,
    leave:()=>ui.confirm("저장하지 않은 변경","이 파일의 미저장 내용을 임시 보관하고 이동할까요?","이동",false),
  };
  saveButton.onclick=save;
  formatButton.onclick=format;
  $("agent-editor-search").onclick=()=>surface?.search();
  $("agent-download-file").onclick=()=>{
    if(current&&!current.isNew)location.href="/api/files/download?"+new URLSearchParams({project_id:current.project,path:current.path});
  };
  window.addEventListener("beforeunload",event=>{
    if([...drafts.values()].some(dirty)){event.preventDefault();event.returnValue="";}
  });
})();
