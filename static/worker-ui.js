"use strict";
(() => {
  const agent=window.GPTAgent, ui=window.GPTSettings, $=id=>document.getElementById(id);
  const treeStates=new Map();
  const terminal=new Set(["completed","failed","cancelled","recovery_required","budget_exhausted"]);
  const statusLabel={queued:"대기",running:"실행 중",waiting_approval:"승인 대기",completed:"완료",
    failed:"실패",cancelled:"중단",budget_exhausted:"한도 도달",recovery_required:"재시작으로 중단"};
  function node(parent,tag,text,style=""){
    const element=document.createElement(tag);
    if(text!==undefined)element.textContent=text;
    element.className=style;parent.append(element);
    return element;
  }
  function path(run){return "/api/runs/"+encodeURIComponent(run.id)+"/tasks";}
  function detailKey(task){return task.generation+":"+task.status;}
  async function drawDetail(state,view){
    if(view.detail.hidden||view.loading||view.detailKey===detailKey(view.task))return;
    view.loading=true;
    try{
      const result=await agent.api(path(state.run)+"/"+encodeURIComponent(view.task.id));
      const detail=view.detail;
      detail.replaceChildren();
      node(detail,"h4","작업 계약");node(detail,"pre",JSON.stringify(result.contract,null,2));
      if(result.task.envelope){node(detail,"h4","결과");node(detail,"pre",JSON.stringify(result.task.envelope,null,2));}
      node(detail,"h4","도구 실행 기록");
      for(const item of result.transcript){
        node(detail,"p",item.type+" · "+(item.data.text||item.data.name||item.data.tool||""),"setting-help");
      }
      for(const source of result.evidence.sources){
        detail.append(ui.button(source.title,()=>window.GPTEvidence.openSource(source.id,{
          chatId:state.run.chat_id,messageId:state.run.answer_id,pending:!terminal.has(state.run.status)
        })));
      }
      view.detailKey=detailKey(result.task);
    }catch(error){
      if(!view.detail.children.length)node(view.detail,"p",error.message,"setting-status");
    }finally{
      view.loading=false;
    }
  }
  function addWorker(state,task){
    const card=node(state.list,"article",undefined,"worker-entry");
    const title=node(card,"strong");
    const status=node(card,"p",undefined,"setting-help");
    const actions=node(card,"div",undefined,"setting-actions");
    const detail=node(card,"div",undefined,"worker-detail");
    detail.hidden=true;
    const view={task,title,status,detail,detailKey:null,loading:false};
    const expand=ui.button("계약·결과·기록",()=>{
      detail.hidden=!detail.hidden;
      expand.setAttribute("aria-expanded",String(!detail.hidden));
      if(!detail.hidden)view.detailKey=null;
      void drawDetail(state,view);
    });
    expand.setAttribute("aria-expanded","false");
    view.stop=ui.button("하위 작업 중단",async()=>{
      view.stop.disabled=true;
      try{await agent.api("/api/runs/"+encodeURIComponent(task.id)+"/cancel",{});await drawTree(state);}
      catch(error){state.notice.textContent=error.message;}
      finally{view.stop.disabled=false;}
    },"danger");
    actions.append(expand,view.stop);
    state.workers.set(task.id,view);
    return view;
  }
  async function drawTree(state){
    if(!state.root.isConnected)return;
    if(state.loading){state.refresh=true;return;}
    state.loading=true;
    try{
      const data=await agent.api(path(state.run));
      state.notice.textContent=data.tasks.length?"":"이 작업에서 위임한 하위 작업이 없습니다.";
      for(const task of data.tasks){
        const view=state.workers.get(task.id)||addWorker(state,task);
        view.task=task;
        const finish=terminal.has(task.status);
        const seconds=Math.round(((finish?Date.parse(task.updated_at):Date.now())-Date.parse(task.created_at))/1000);
        view.title.textContent=(task.role||task.task_key)+" · "+task.profile+" · "+task.model+
          (task.permission_tier==="write"?" · 쓰기":"");
        view.status.textContent=(statusLabel[task.status]||task.status)+" · "+Math.max(0,seconds)+
          "초 · "+task.usage.total_tokens+" 토큰";
        view.stop.hidden=finish;
        void drawDetail(state,view);
      }
    }catch(error){state.notice.textContent=error.message;}
    finally{
      state.loading=false;
      if(state.refresh){state.refresh=false;queueMicrotask(()=>drawTree(state));}
    }
  }
  function mount(card,run){
    const existing=treeStates.get(run.id);
    if(existing){
      const justFinished=!terminal.has(existing.run.status)&&terminal.has(run.status);
      existing.run=run;
      if(justFinished)void drawTree(existing);
      return;
    }
    const root=node(card,"section",undefined,"worker-tree settings-surface");
    node(root,"h4","하위 에이전트");
    const notice=node(root,"p",undefined,"setting-help");
    const list=node(root,"div",undefined,"worker-list");
    const state={root,list,notice,run,workers:new Map(),loading:false,refresh:false};
    treeStates.set(run.id,state);
    queueMicrotask(()=>drawTree(state));
  }
  window.GPTWorkerUI={mount};
  window.addEventListener("gpt-agent-event",({detail})=>{
    if(detail.event.type==="task.updated"||detail.event.type==="task.batch_delivered"){
      const state=treeStates.get(detail.run.id);
      if(state)drawTree(state);
    }
  });
  setInterval(()=>{
    for(const state of treeStates.values())if(!terminal.has(state.run.status))drawTree(state);
  },1800);

  const settings=$("worker-settings");
  if(!settings)return;
  settings.innerHTML=`<form id="worker-settings-form" class="setting-card">
    <label class="setting-field">설정 범위<select id="worker-scope"></select></label>
    <label class="setting-switch-row"><span>새 대화에서 기본 사용</span><input id="worker-default-enabled" type="checkbox" role="switch"></label>
    <label class="setting-switch-row"><span>하위 에이전트의 파일 쓰기 허용</span><input id="worker-write-enabled" type="checkbox" role="switch"></label>
    <p class="setting-help">파일 쓰기는 로컬 Git 프로젝트의 실행 모드에서만 가능합니다. 작업별 전용 worktree에 커밋한 후 주 에이전트가 변경을 통합합니다.</p>
    <label class="setting-field">동시에 실행할 하위 에이전트<input id="worker-concurrency" type="number" min="1" max="4" required></label>
    <datalist id="worker-model-options"></datalist><div id="worker-profiles"></div>
    <div class="setting-save" data-save-bar hidden><span>저장하지 않은 변경</span><button type="submit" data-variant="primary">저장</button></div>
    <p id="worker-settings-status" class="setting-status" role="status"></p>
  </form>`;
  const efforts=["default","none","minimal","low","medium","high","xhigh","max"];
  const names=["default","light"];
  for(const name of names){
    const section=node($("worker-profiles"),"section",undefined,"setting-fields-stack");
    node(section,"h4",name==="default"?"기본 프로필":"경량 프로필");
    section.insertAdjacentHTML("beforeend",`<label class="setting-field">모델<input id="worker-model-${name}" maxlength="128" list="worker-model-options" placeholder="비우면 대화 모델" autocomplete="off"></label>
      <label class="setting-field">추론 수준<select id="worker-effort-${name}"></select></label><p class="setting-help" id="worker-check-${name}" role="status"></p>`);
    $("worker-effort-"+name).replaceChildren(...efforts.map(effort=>new Option(effort==="default"?"모델 기본":effort,effort)));
  }
  const form=$("worker-settings-form"),scope=$("worker-scope"),status=$("worker-settings-status");
  const settingPath=()=>"/api/workers/settings"+(scope.value?"?project_id="+encodeURIComponent(scope.value):"");
  let data=null, serial=0, polling=null;
  const draft=ui.track(form,{snapshot:()=>values(),reset:()=>{if(data)fill(data);}});
  function values(){
    return Object.assign({enabled:$("worker-default-enabled").checked,write_enabled:$("worker-write-enabled").checked,concurrency:Number($("worker-concurrency").value)},
      ...names.map(name=>({[name]:{model:$("worker-model-"+name).value.trim(),reasoning_effort:$("worker-effort-"+name).value}})));
  }
  function checks(value){
    clearTimeout(polling);
    for(const name of names){
      const check=value.checks[name];
      const label=$("worker-check-"+name);
      label.textContent=check.status==="pending"?"도구 호출 검사 중":check.status==="unchecked"?"도구 호출 검사 기록 없음":
        `도구 호출 검사 ${check.passed}/${check.total} 통과`+(check.rate<1?" · 이 프로필의 결과를 확인하세요.":"");
    }
    if(names.some(name=>value.checks[name].status==="pending")){
      const ticket=serial;
      polling=setTimeout(async()=>{
        try{const result=await agent.api(settingPath());if(ticket===serial)checks(result);}catch{}
      },1400);
    }
  }
  function fill(value){
    $("worker-default-enabled").checked=value.effective.enabled;
    $("worker-write-enabled").checked=value.effective.write_enabled;
    $("worker-concurrency").value=value.effective.concurrency;
    for(const name of names){
      const profile=value.settings[name];
      $("worker-model-"+name).value=profile?.model||"";
      $("worker-effort-"+name).value=profile?.reasoning_effort||"default";
    }
    checks(value);
  }
  async function load(){
    const ticket=++serial;
    try{
      const value=await agent.api(settingPath());
      if(ticket!==serial)return;
      data=value;fill(value);draft.saved();status.textContent="";
    }catch(error){status.textContent=error.message;}
  }
  scope.dataset.selected="";
  scope.onchange=async()=>{
    const next=scope.value;
    if(!await ui.discard(form)){scope.value=scope.dataset.selected;return;}
    scope.dataset.selected=next;await load();
  };
  form.onsubmit=async event=>{
    event.preventDefault();
    try{
      data=await agent.api("/api/workers/settings",{project_id:scope.value||null,settings:values()});
      fill(data);draft.saved();status.textContent="저장됨";
      window.dispatchEvent(new Event("gpt-worker-settings-saved"));
    }catch(error){status.textContent=error.message;}
  };
  window.addEventListener("gpt-settings-page",async({detail})=>{
    if(detail.section!=="workers"||draft.dirty()&&data)return;
    await window.GPTProjects.ready;
    const value=scope.value;
    scope.replaceChildren(new Option("전역 기본값",""),...window.GPTProjects.listedProjects.map(project=>new Option(project.name,project.id)));
    scope.value=value;
    void load();
    try{
      const options=await agent.api("/api/models");
      const filter=window.GPTModelFilter;
      const ids=(options.models||[]).map(model=>model.id).filter(id=>!filter||filter.isDisplayedModel(id));
      const sorted=filter?filter.sortModelsNewest(ids):ids;
      $("worker-model-options").replaceChildren(...sorted.map(id=>new Option(id,id)));
    }catch{}
  });
})();
