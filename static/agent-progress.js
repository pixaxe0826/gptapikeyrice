"use strict";
(() => {
  const terminal=new Set(["completed","failed","cancelled","recovery_required","budget_exhausted"]);
  const ended={completed:"작업 완료",failed:"작업 중 오류 발생",cancelled:"작업 중단",recovery_required:"재개 전 상태 확인 필요",budget_exhausted:"설정한 한도에서 일시 정지"};
  const runs=new Map(),latest=new Map(),empty=[];let chat=null;
  const status=document.createElement("span");status.id="agent-progress";status.role="status";status.hidden=true;
  document.getElementById("agent-open").after(status);
  const resume=document.createElement("button");resume.id="agent-resume";resume.className="agent-open-button";resume.textContent="이어서";resume.hidden=true;status.after(resume);
  resume.onclick=()=>window.GPTWorkspace.action(async()=>{
    resume.disabled=true;
    try{await window.GPTAgent.resumeChat(chat);}finally{resume.disabled=false;}
  });
  function remember(run) {
    let state=runs.get(run.id);
    if(!state) {
      state={run:{...run},entries:new Map(),approvals:new Map(),resolved:new Set(),questions:new Map(),resolvedQuestions:new Set(),resources:new Map(),revision:0,drawn:-1,
             liveTokens:run.usage?.total_tokens||0,liveCached:run.usage?.cached_input_tokens||0,
             liveMeasured:run.usage?.cache_measured_input_tokens||0,liveUsd:run.usage?.estimated_usd||0,
             seenUsageSeqs:new Set(),thinkingText:"",thinkingStep:0,activeCmd:null,cmdPollAt:0,finalCmdPolled:false};
      runs.set(run.id,state);
    } else if(Date.parse(run.updated_at)>=Date.parse(state.run.updated_at)) {
      Object.assign(state.run,run);
      if(run.usage?.total_tokens)state.liveTokens=run.usage.total_tokens;
      if(run.usage?.cached_input_tokens!=null)state.liveCached=run.usage.cached_input_tokens;
      if(run.usage?.cache_measured_input_tokens!=null)state.liveMeasured=run.usage.cache_measured_input_tokens;
      if(run.usage?.estimated_usd!=null)state.liveUsd=run.usage.estimated_usd;
    }
    for(const entry of run.progress||[])add(state,entry);
    for(const approval of run.approvals||[]) {
      if(state.resolved.has(approval.id)||state.approvals.has(approval.id))continue;
      let args={};
      try{args=JSON.parse(approval.args);}catch{}
      state.approvals.set(approval.id,{...approval,arguments:args});
    }
    for(const q of run.pending_questions||[]) {
      if(state.resolvedQuestions.has(q.id)||state.questions.has(q.id))continue;
      state.questions.set(q.id,q);
    }
    const previous=runs.get(latest.get(run.chat_id));
    if(!previous||Date.parse(run.created_at)>=Date.parse(previous.run.created_at))latest.set(run.chat_id,run.id);
    return state;
  }
  function add(state,entry) {
    if(!Number.isInteger(entry.seq)||typeof entry.text!=="string"||!entry.text.trim())return;
    if(state.entries.has(entry.seq))return;
    state.entries.set(entry.seq,entry);state.revision++;
    if(state.entries.size>80)state.entries.delete(Math.min(...state.entries.keys()));
  }
  function duration(seconds) {
    seconds=Math.max(0,Math.floor(seconds));
    return seconds<60?seconds+"초":Math.floor(seconds/60)+"분"+(seconds%60?" "+seconds%60+"초":"");
  }
  function approvalCard(state, value, full = false) {
    const card=document.createElement("section");
    card.className="agent-approval settings-surface";card.dataset.approval=value.id;
    const title=document.createElement("strong");
    title.textContent="승인 요청 · "+(value.worker?"하위 에이전트 "+value.worker+" · ":"")+value.tool;card.append(title);
    const args=value.arguments||{};
    const summary=args.argv?.join(" ")||args.script||[args.remote,args.branch,args.repo,args.path].filter(Boolean).join(" · ");
    if(summary) {
      const text=document.createElement("p");
      text.textContent=summary.length>180?summary.slice(0,177)+"…":summary;card.append(text);
    }
    if(full) {
      const detail=document.createElement("pre");detail.textContent=JSON.stringify(args,null,2);card.append(detail);
    }
    const actions=document.createElement("div");actions.className="setting-actions";
    const status=document.createElement("p");status.className="setting-status";status.role="status";
    const ui=window.GPTSettings, workspace=window.GPTWorkspace;
    async function decide(allow, remember) {
      if(value.saving)return;
      value.saving=true;for(const button of actions.children)button.disabled=true;
      try {
        await window.GPTAgent.api("/api/approvals/"+encodeURIComponent(value.id),{allow,remember});
        resolve(state,value.id);
      } catch(error) {
        status.textContent=error.message;status.dataset.error="true";
        for(const button of actions.children)button.disabled=false;
      } finally { value.saving=false; }
    }
    actions.append(ui.button("이번만 허용",()=>decide(true,false),"primary"),ui.button("거절",()=>decide(false,false),"danger"));
    if(full&&value.tool==="git_push")actions.append(ui.button("프로젝트에서 허용",()=>decide(true,true)));
    if(!full)actions.append(ui.button("자세히",()=>{
      workspace.open(true,false);workspace.selectTab("activity");
      document.querySelector(`#agent-approvals [data-approval="${CSS.escape(value.id)}"] button`)?.focus();
    }));
    card.append(actions,status);return card;
  }
  function resolve(state,id) {
    state.resolved.add(id);state.approvals.delete(id);draw();
  }
  function drawApprovals(state, done) {
    const pending=done?[]:[...state.approvals.values()];
    const signature=pending.map(value=>value.id).join(",");
    if(state.approvalSignature!==signature) {
      state.approvalSignature=signature;
      state.approvalCards.replaceChildren(...pending.map(value=>approvalCard(state,value)));
    }
    return pending;
  }
  function drawQuestions(state, done) {
    if(!state.questionCards||!window.GPTQuestions)return;
    const items=[...state.questions.values()].filter(q=>!done||state.resolvedQuestions.has(q.id));
    const signature=items.map(q=>q.id+":"+(state.resolvedQuestions.has(q.id)?"1":"0")).join(",");
    if(state.questionSignature!==signature) {
      state.questionSignature=signature;
      state.questionCards.replaceChildren(...items.map(q=>window.GPTQuestions.renderCard(q,{
        onResolved:(qid,result)=>{
          state.resolvedQuestions.add(qid);
          window.GPTQuestions.markResolved(qid,result);
          state.questionSignature=null;
          draw();
        },
      })));
    }
  }
  function addResources(state, item) {
    const value=item.data.result||{};
    const workspace=window.GPTWorkspace;
    if(value.artifact_id&&["create_artifact","update_artifact"].includes(item.data.name)) {
      state.resources.set("rich-artifact:"+value.artifact_id,{
        label:"아티팩트 · "+(value.title||"보기"),
        open:()=>window.GPTArtifacts?.openArtifact?.(value.artifact_id),
      });
    }
    if(value.change_id)state.resources.set("diff:"+value.change_id,{
      label:"변경 · "+(value.path||"diff"),async open(){
        workspace.open(true,false);await workspace.selectTab("changes");
        await workspace.action(()=>workspace.showDiff(value.change_id));
      },
    });
    if(value.command_id)state.resources.set("command:"+value.command_id,{
      label:"명령 · "+(value.argv?.[0]?.split(/[\\/]/).at(-1)||"결과"),async open(){
        workspace.open(true,false);await workspace.selectTab("commands");
        await workspace.action(()=>workspace.openCommand(value.command_id));
      },
    });
    for(const ref of (Array.isArray(value.evidence)?value.evidence:[]).slice(0,3)) {
      if(!ref?.id)continue;
      state.resources.set("evidence:"+ref.id,{
        label:"근거 · "+(ref.title||"기록"),
        open:()=>window.GPTEvidence.openSource(ref.id,{chatId:state.run.chat_id,messageId:state.run.answer_id}),
      });
    }
    while(state.resources.size>12)state.resources.delete(state.resources.keys().next().value);
  }
  function showResources(state) {
    const ids=[...state.resources.keys()].join(",");
    if(state.resourceLinks.dataset.ids===ids)return;
    state.resourceLinks.dataset.ids=ids;
    state.resourceLinks.replaceChildren(...[...state.resources.values()].reverse().map(item=>
      window.GPTSettings.button(item.label,item.open)));
  }
  function view(state) {
    if(state.card)return;
    const card=state.card=document.createElement("section");card.className="agent-work-progress";
    card.setAttribute("aria-label","작업 진행 상황");card.dataset.runId=state.run.id;
    const row=document.createElement("div");row.className="agent-progress-row";row.role="status";
    const dot=document.createElement("span");dot.className="agent-progress-dot";dot.ariaHidden="true";
    const label=state.label=document.createElement("strong");
    const elapsed=state.elapsed=document.createElement("time");elapsed.className="agent-progress-elapsed";
    row.append(dot,label,elapsed);
    const message=state.message=document.createElement("p");message.className="agent-progress-message";
    const records=state.records=document.createElement("ol");records.className="agent-progress-records";
    records.id="progress-"+state.run.id;
    const details=window.GPTSettings.disclosure("진행 기록",records);
    details.classList.add("agent-progress-history","settings-surface");
    state.summary=details.firstElementChild;
    const plan=state.plan=document.createElement("ol");plan.className="agent-progress-records";
    plan.setAttribute("aria-label","작업 계획");
    const rules=state.rules=document.createElement("p");rules.className="agent-progress-message";
    const decisions=state.decisions=document.createElement("ul");decisions.className="agent-progress-decisions";
    const approvals=state.approvalCards=document.createElement("div");
    const questions=state.questionCards=document.createElement("div");
    const links=state.resourceLinks=document.createElement("div");links.className="setting-actions settings-surface agent-progress-links";
    const metrics=state.metrics=document.createElement("div");metrics.className="agent-live-metrics";metrics.hidden=true;
    const thinkingDetails=state.thinkingDetails=document.createElement("details");thinkingDetails.className="agent-live-thinking";thinkingDetails.hidden=true;
    const thinkingSummary=document.createElement("summary");thinkingSummary.textContent="추론 요약";
    const thinkingBody=state.thinkingBody=document.createElement("pre");thinkingBody.className="agent-live-pre";
    thinkingDetails.append(thinkingSummary,thinkingBody);
    const cmdDetails=state.cmdDetails=document.createElement("details");cmdDetails.className="agent-live-cmd";cmdDetails.hidden=true;
    const cmdSummary=state.cmdSummary=document.createElement("summary");cmdSummary.textContent="실행 중 명령 출력";
    const cmdBody=state.cmdBody=document.createElement("pre");cmdBody.className="agent-live-pre";
    cmdDetails.append(cmdSummary,cmdBody);
    card.append(row,metrics,message,thinkingDetails,cmdDetails,plan,rules,decisions,approvals,questions,links,details);
    if(state.run.persistent)window.GPTPersistent?.mount(card,state.run);
    if(state.run.workers_enabled)window.GPTWorkerUI.mount(card,state.run);
  }
  function draw() {
    const current=runs.get(latest.get(chat));
    status.textContent=current&&!terminal.has(current.run.status)?current.lastLabel||"작업 준비 중":"";
    status.hidden=!status.textContent;
    resume.hidden=!current||!terminal.has(current.run.status)||current.run.status==="completed";
    const detailCards=document.getElementById("agent-approvals");
    const pendingDetails=[];
    for(const state of runs.values()) {
      if(state.run.chat_id!==chat)continue;
      if(!terminal.has(state.run.status))pendingDetails.push(...[...state.approvals.values()].map(value=>[state,value]));
      const article=[...document.querySelectorAll(".message.assistant")].find(node=>node.dataset.messageId===state.run.answer_id);
      if(!article)continue;
      view(state);
      if(state.card.parentElement!==article)article.querySelector(".message-content").before(state.card);
      const entries=[...state.entries.values()].sort((a,b)=>a.seq-b.seq),last=entries.at(-1);
      const done=terminal.has(state.run.status);
      drawApprovals(state,done);drawQuestions(state,done);showResources(state);
      state.card.classList.toggle("is-finished",done);
      state.card.classList.toggle("is-persistent",!!state.run.persistent);
      const label=state.connectionLost?"진행 상황 연결 확인 필요":done?ended[state.run.status]:last?.kind==="message"?"작업 중":last?.text||"작업 준비 중";
      state.label.textContent=label;state.lastLabel=label;
      const finish=done?Date.parse(state.run.updated_at):Date.now();
      const elapsedSeconds=Math.max(0,Math.floor((finish-Date.parse(state.run.created_at))/1000));
      state.elapsed.textContent=duration(elapsedSeconds);
      const metricParts=[];
      if(state.run.step>0)metricParts.push("스텝 "+state.run.step);
      const toks=state.liveTokens||state.run.usage?.total_tokens||0;
      if(toks>0) {
        let tokText=toks.toLocaleString("ko-KR")+" 토큰";
        if(state.liveMeasured>0)tokText+=` (캐시 ${Math.round(100*state.liveCached/state.liveMeasured)}%)`;
        metricParts.push(tokText);
      }
      const usd=state.liveUsd||state.run.usage?.estimated_usd||0;
      if(usd>0) {
        const usdStr=usd<0.01?`~$${usd.toFixed(4)}`:`~$${usd.toFixed(2)}`;
        const cap=state.run.max_cost_usd?` / 한도 $${Number(state.run.max_cost_usd).toFixed(2)}`:"";
        metricParts.push(usdStr+cap);
      }
      state.metrics.textContent=metricParts.join(" · ");
      state.metrics.hidden=!metricParts.length;
      if(state.thinkingText) {
        state.thinkingDetails.hidden=false;
        if(state.thinkingBody.textContent!==state.thinkingText) {
          state.thinkingBody.textContent=state.thinkingText;
          if(state.thinkingDetails.open)state.thinkingBody.scrollTop=state.thinkingBody.scrollHeight;
        }
      }
      if(!done && state.run.chat_id===chat && Date.now()-(state.cmdPollAt||0)>=2500) {
        const hasCmd=last&&(last.phase==="command"||/명령|실행 결과/.test(last.text||""));
        if(hasCmd || state.activeCmd) {
          state.cmdPollAt=Date.now();
          pollLiveCommand(state);
        }
      } else if(done && state.activeCmd && !state.activeCmd.finished && !state.finalCmdPolled) {
        state.finalCmdPolled=true;
        pollLiveCommand(state);
      }
      if(state.activeCmd) {
        const cmd=state.activeCmd;
        const tail=[cmd.stdout_tail,cmd.stderr_tail?`[stderr]\n${cmd.stderr_tail}`:""].filter(Boolean).join("\n");
        const cmdTitle=(cmd.argv||[]).slice(0,3).join(" ").slice(0,60)||"명령";
        const isFinished=!!cmd.finished || done;
        const statusPart=cmd.finished?` (${cmd.exit_code??cmd.status})`:"";
        state.cmdSummary.textContent=(isFinished?`명령 출력${statusPart} · `:"실행 중 출력 · ")+cmdTitle;
        state.cmdDetails.hidden=!tail && isFinished;
        if(tail && state.cmdBody.textContent!==tail) {
          state.cmdBody.textContent=tail;
          if(state.cmdDetails.open)state.cmdBody.scrollTop=state.cmdBody.scrollHeight;
        }
      }
      if(state.run.persistent)window.GPTPersistent?.mount(state.card,state.run,{activity:label,elapsedSeconds});
      if(state.run.workers_enabled)window.GPTWorkerUI.mount(state.card,state.run);
      const message=[...entries].reverse().find(entry=>entry.kind==="message");
      state.message.textContent=message?.text||"";state.message.hidden=!!state.run.persistent||!message||done;
      const plan=state.run.plan||empty;
      if(state.drawnPlan!==plan) {
        state.plan.replaceChildren(...plan.map(step=>{
          const item=document.createElement("li");
          const label={pending:"대기",in_progress:"진행 중",completed:"완료"};
          item.textContent=label[step.status]+" · "+step.title;
          return item;
        }));
        state.plan.hidden=!plan.length;
        state.drawnPlan=plan;
      }
      const rules=state.run.repository_rules||[];
      state.rules.textContent=rules.length?"저장소 지침 · "+rules.map(rule=>rule.path+(rule.truncated?" (일부)":"")).join(", "):"";
      state.rules.hidden=!rules.length;
      const decisions=state.run.decisions;
      if(state.drawnDecisions!==decisions) {
        state.decisions.replaceChildren();
        for(const text of [decisions?.recall && "이전 대화 검색: "+decisions.recall,
          decisions?.evidence_level && "근거 수준: "+({none:"없음",auto:"자동",strict:"엄격"}[decisions.evidence_level])]) {
          if(!text) continue;
          const item=document.createElement("li");item.textContent=text;state.decisions.append(item);
        }
        state.drawnDecisions=decisions;
      }
      if(state.drawn!==state.revision) {
        state.records.replaceChildren();
        for(const entry of entries) {
          const li=document.createElement("li");
          li.className="agent-progress-record"+(entry.kind==="message"?" is-message":"");
          const time=document.createElement("time");time.textContent=new Date(entry.created_at).toLocaleTimeString("ko-KR",{hour:"2-digit",minute:"2-digit",second:"2-digit"});
          const text=document.createElement("span");text.textContent=entry.text+(entry.kind==="waiting"?" · "+duration(entry.elapsed_seconds||0)+" 경과":"");
          li.append(time,text);state.records.append(li);
        }
        state.summary.textContent="진행 기록"+(entries.length?" · "+entries.length:"");
        state.drawn=state.revision;
      }
    }
    const activity=document.getElementById("agent-activity-log");
    if(activity&&window.GPTWorkspace.tab==="activity") {
      window.GPTWorkspace.guide?.("activity",!current);
      const last=current?[...current.entries.values()].slice(-12).reverse():[];
      const lines=[current?.lastLabel||"이 대화의 작업 진행과 승인 요청을 확인합니다.",...last.map(entry=>entry.text)];
      const key=lines.join("\n");
      if(activity.dataset.lines!==key){
        activity.dataset.lines=key;
        const heading=document.createElement("h4");heading.textContent=lines.shift();
        const list=document.createElement("ul");list.className="setting-list";
        for(const text of lines){const row=document.createElement("li");row.textContent=text;list.append(row);}
        activity.replaceChildren(heading,list);
      }
    }
    if(detailCards) {
      const ids=pendingDetails.map(([,value])=>value.id).join(",");
      if(detailCards.dataset.ids!==ids) {
        detailCards.dataset.ids=ids;
        detailCards.replaceChildren(...pendingDetails.map(([state,value])=>approvalCard(state,value,true)));
      }
    }
    if(current&&!terminal.has(current.run.status)) {
      status.textContent=current.lastLabel||"작업 준비 중";status.hidden=false;
    }
  }
  window.addEventListener("gpt-agent-chat",async event=>{
    chat=event.detail.chatId;draw();
    if(chat&&await window.GPTAgent.ready) {
      const target=chat;
      try {
        const {run}=await window.GPTAgent.api("/api/runs?chat_id="+encodeURIComponent(target));
        if(run)remember(run);
        if(chat===target)draw();
      } catch { /* A disconnected stream must not erase saved reports. */ }
    }
  });
  window.addEventListener("gpt-agent-run-started",event=>{remember(event.detail.run);draw();});
  window.addEventListener("gpt-conversation-rendered",draw);
  window.addEventListener("gpt-agent-event",event=>{
    const {run,event:item}=event.detail,state=remember(run);
    if(item.type==="settled")Object.assign(state.run,item.data);
    else if(item.type.startsWith("run.")&&item.data.status) {
      state.run.status=item.data.status;state.run.updated_at=item.created_at||state.run.updated_at;
    }
    if(item.type==="approval.requested"&&!state.resolved.has(item.data.id)&&!state.approvals.has(item.data.id))
      state.approvals.set(item.data.id,item.data);
    if(item.type==="approval.resolved")resolve(state,item.data.id);
    if(item.type==="question.requested"&&item.data?.id&&!state.questions.has(item.data.id))
      state.questions.set(item.data.id,item.data);
    if(item.type==="question.resolved"&&item.data?.id) {
      state.resolvedQuestions.add(item.data.id);
      window.GPTQuestions?.markResolved?.(item.data.id,item.data);
      state.questionSignature=null;
    }
    if(item.type==="tool.result")addResources(state,item);
    if(item.type==="plan.updated")state.run.plan=item.data.steps;
    if(item.type==="run.decisions")state.run.decisions=item.data;
    if(item.type==="repository_rules.loaded") {
      const paths=new Map((state.run.repository_rules||[]).map(rule=>[rule.path,rule]));
      for(const rule of item.data.paths)paths.set(rule.path,rule);
      state.run.repository_rules=[...paths.values()];
    }
    if(item.type==="persistent.state"||item.type==="persistent.evaluation"||item.type==="persistent.steered") {
      state.run.persistent=item.data;
    }
    if(item.type==="round.start"&&typeof item.data?.step==="number") {
      state.run.step=item.data.step;
    }
    if(item.type==="usage"&&item.data) {
      if(Number.isInteger(item.data.run_total_tokens)) {
        state.liveTokens=item.data.run_total_tokens;
        if(Number.isInteger(item.data.run_cached_input_tokens))state.liveCached=item.data.run_cached_input_tokens;
        if(Number.isInteger(item.data.run_cache_measured_input_tokens))state.liveMeasured=item.data.run_cache_measured_input_tokens;
      } else if(!state.seenUsageSeqs.has(item.seq)) {
        state.seenUsageSeqs.add(item.seq);
        if(Number.isInteger(item.data.total_tokens))state.liveTokens=(state.liveTokens||0)+item.data.total_tokens;
        const cached=item.data.cache_read_input_tokens??item.data.input_tokens_details?.cached_tokens;
        if(Number.isInteger(cached)&&Number.isInteger(item.data.input_tokens)) {
          state.liveCached=(state.liveCached||0)+cached;
          state.liveMeasured=(state.liveMeasured||0)+item.data.input_tokens;
        }
      }
      if(typeof item.data.run_estimated_usd==="number")state.liveUsd=item.data.run_estimated_usd;
      else if(typeof item.data.estimated_usd==="number"&&!state.seenUsageSeqs.has("usd:"+item.seq)) {
        state.seenUsageSeqs.add("usd:"+item.seq);
        state.liveUsd=(state.liveUsd||0)+item.data.estimated_usd;
      }
    }
    if(item.type==="thinking.delta"&&typeof item.data?.text==="string") {
      const stepNum=item.data.step||0;
      const sep=state.thinkingText&&stepNum&&state.thinkingStep&&stepNum!==state.thinkingStep?"\n\n":"";
      if(stepNum)state.thinkingStep=stepNum;
      state.thinkingText=((state.thinkingText||"")+sep+item.data.text).slice(-12000);
    }
    if(item.type==="tool.start"&&["run_command","poll_command","shell_script"].includes(item.data?.name)) {
      state.cmdPollAt=0;
    }
    if(item.type==="progress.report"||item.type==="assistant.commentary") {
      add(state,{...item.data,seq:item.seq,created_at:item.created_at,
                 kind:item.type==="assistant.commentary"?"message":item.data.kind||"activity"});
    }
    state.connectionLost=item.type==="connection.error";
    draw();
  });
  async function pollLiveCommand(state) {
    try {
      const live=await window.GPTAgent.api("/api/runs/"+encodeURIComponent(state.run.id)+"/live");
      if(live?.active_command)state.activeCmd=live.active_command;
      if(typeof live?.step==="number")state.run.step=live.step;
      if(live?.usage?.total_tokens)state.liveTokens=live.usage.total_tokens;
      if(live?.usage?.estimated_usd!=null)state.liveUsd=live.usage.estimated_usd;
      draw();
    } catch { /* Non-fatal live telemetry poll. */ }
  }
  window.addEventListener("gpt-agent-panel-refresh",event=>{if(event.detail.tab==="activity")draw();});
  setInterval(draw,1000);
})();
