"use strict";
(() => {
  const workspace=window.GPTWorkspace,agent=window.GPTAgent,ui=window.GPTSettings,$=id=>document.getElementById(id);
  const terminal=new Set(["completed","failed","cancelled","recovery_required"]);
  const modes={local:"로컬 인용",local_ai:"로컬 인용 + AI",web:"웹 팩트체크"};
  const labels={matched:"일치",partial:"일부 일치",wrong_location:"위치만 틀림",unsupported_in_doc:"관련 내용 없음",
    conflict:"내용 충돌",location_not_found:"위치 없음",file_not_found:"파일 없음",file_uncertain:"파일 불확실",uncited:"근거 미표기",
    supported:"근거 있음",partially_supported:"일부만 맞음",refuted:"근거와 충돌",insufficient:"근거 부족",error:"오류"};
  const states={queued:"대기",running:"검증 중",completed:"검증 완료",failed:"검증 실패",cancelled:"중단",recovery_required:"재검사 필요"};
  const modelFields=[["extract_model","주장 분해"],["search_model","웹 검색"],["judge_model","고정 판정"],["luna_model","Luna · 경량"],["terra_model","Terra · 라우터/표준"],["sol_model","Sol · 정밀"]];
  let source=null,current=null,settings=null,generation=0,polling=false,manualProject=null;
  const section=document.createElement("section");section.id="agent-verification";section.className="agent-section settings-surface";section.hidden=true;
  section.innerHTML=`<div class="setting-card">
    <h4>인용과 주장 확인</h4>
    <label class="setting-field">검증 방식<select id="verification-mode"><option value="local">로컬 인용 · 추가 API 없음</option><option value="local_ai">로컬 인용 + AI 의미 판정</option><option value="web">웹 팩트체크</option></select><small id="verification-mode-note" class="setting-help"></small></label>
    <label class="setting-field">검증할 답변<textarea id="verification-input" rows="6" maxlength="120000" placeholder="검증할 답변 또는 텍스트"></textarea><small id="verification-origin" class="setting-help"></small></label>
    <div class="setting-actions"><button id="verification-start" type="button" data-variant="primary">검증 실행</button><button id="verification-cancel" type="button" data-variant="danger" hidden>중단</button></div>
    <div class="verification-status"><strong id="verification-status" role="status"></strong><span id="verification-usage" class="setting-badge"></span></div>
    <p id="verification-warning" class="verification-warning" hidden></p>
    <div id="verification-counts" class="verification-counts"></div><div id="verification-results"></div>
    <div id="verification-highlight"></div><div id="verification-report-links" class="setting-actions"></div>
  </div>
  <div class="setting-card">
    <label class="setting-field">검증 기록<select id="verification-history"><option value="">기록 선택</option></select></label>
    <form id="verification-settings-form" class="setting-fields-stack">
      <label class="setting-switch-row">Terra가 판정 모델 자동 선택<input id="verification-dynamic" type="checkbox" role="switch"></label>
      <div id="verification-model-fields"></div>
      <label class="setting-field">검증 추론 수준<select id="verification-effort"><option>none</option><option>low</option><option>medium</option><option>high</option></select></label>
      <label class="setting-field">최대 웹 주장 수<input id="verification-claims" type="number" min="1" max="12" required></label>
      <div class="setting-actions"><button data-variant="primary" type="submit">검증 설정 저장</button></div>
    </form>
  </div>`;
  workspace.panel.append(section);
  function disclose(node,label) {
    const placeholder=document.createElement("div");
    node.replaceWith(placeholder);
    const element=ui.disclosure(label,node);
    placeholder.replaceWith(element);
    return element;
  }
  const sourceView=disclose($("verification-highlight"),"답변 하이라이트");
  sourceView.id="verification-source-view";sourceView.hidden=true;
  disclose($("verification-settings-form"),"검증 모델 설정").id="verification-settings";
  const diagnostic=document.createElement("div");diagnostic.id="verification-diagnostic";
  const diagnosticView=ui.disclosure("오류 진단",diagnostic);diagnosticView.hidden=true;
  $("verification-warning").after(diagnosticView);
  for(const [key,label] of modelFields) {
    const row=document.createElement("label");row.className="setting-field";row.textContent=label;
    const input=document.createElement("input");input.id="verification-"+key;input.required=true;input.maxLength=128;
    row.append(input);$("verification-model-fields").append(row);
  }
  function notice(text) {$("verification-warning").textContent=text;$("verification-warning").hidden=!text;}
  function modeNote() {
    $("verification-mode-note").textContent=({
      local:"작업 폴더의 파일·위치·인용문·수치를 로컬에서 대조합니다.",
      local_ai:"관련 문서 발췌를 검증 API에 전송합니다. Terra가 Luna·Terra·Sol 중 판정 모델을 선택합니다.",
      web:"검증 API로 주장을 분해하고 웹 출처를 검색·판정합니다. 추가 API 사용량이 합산됩니다."
    })[$("verification-mode").value];
  }
  $("verification-mode").onchange=modeNote;modeNote();
  async function loadSettings() {
    const data=await agent.api("/api/verification/config");settings=data.settings;
    for(const [key] of modelFields)$("verification-"+key).value=settings[key];
    $("verification-dynamic").checked=settings.dynamic_routing;
    $("verification-effort").value=settings.reasoning_effort;
    $("verification-claims").value=settings.max_claims;
  }
  function origin(project) {
    $("verification-origin").textContent=project ? project.name+" · "+workspace.shortPath(project) : "로컬 인용을 검사하려면 작업 공간 상단에서 프로젝트를 선택하세요.";
    $("verification-origin").title=project?.root||"";
  }
  function clear() {
    diagnosticView.hidden=true;diagnostic.replaceChildren();sourceView.hidden=true;
    current=null;$("verification-results").replaceChildren();$("verification-counts").replaceChildren();
    $("verification-highlight").replaceChildren();$("verification-report-links").replaceChildren();
    $("verification-status").textContent="";$("verification-usage").textContent="";notice("");
    $("verification-cancel").hidden=true;$("verification-start").disabled=false;
  }
  async function open(context) {
    const version=++generation;source=context;manualProject=null;clear();
    workspace.open(true,false);workspace.selectTab("verification");
    if(context.pending){
      $("verification-input").value="";
      $("verification-input").readOnly=true;
      $("verification-start").disabled=true;
      origin(null);
      window.dispatchEvent(new CustomEvent("gpt-verification-source",{detail:context}));
      return;
    }
    const data=await agent.api("/api/verification/source",{chat_id:context.chatId,message_id:context.messageId});
    if(version!==generation)return;
    $("verification-input").value=data.text;$("verification-input").readOnly=true;origin(data.project);
    await history();
    if(version!==generation)return;
    window.dispatchEvent(new CustomEvent("gpt-verification-source",{detail:{...context,project:data.project}}));
  }
  async function history() {
    const version=generation;
    const {jobs}=await agent.api("/api/verification");
    if(version!==generation)return;
    const selected=current?.id||"";const menu=$("verification-history");
    menu.replaceChildren(new Option("기록 선택",""),...jobs.map(job=>new Option(
      new Date(job.created_at).toLocaleString("ko-KR")+" · "+modes[job.mode]+" · "+states[job.status],job.id)));
    menu.value=selected;workspace.guide("verification",!jobs.length&&!current&&!source);
  }
  function text(parent,tag,value,className="") {
    const node=document.createElement(tag);node.className=className;node.textContent=value||"";parent.append(node);return node;
  }
  function external(parent,label,url) {
    try {const value=new URL(url);if(!["http:","https:"].includes(value.protocol)||value.username||value.password)return;}
    catch{return;}
    const link=text(parent,"a",label);link.href=url;link.target="_blank";link.rel="noopener noreferrer";
  }
  function highlight(answer,items) {
    const target=$("verification-highlight");target.replaceChildren();const spans=[];
    for(let index=0;index<items.length;index++) {
      const entry=items[index],span=entry.citation?.span||entry.claim?.span;
      const start=span?answer.indexOf(span):-1;
      if(start>=0)spans.push({start,end:start+span.length,index,verdict:entry.verdict?.verdict||entry.verdict});
    }
    spans.sort((a,b)=>a.start-b.start);let cursor=0;
    for(const span of spans) {
      if(span.start<cursor)continue;
      target.append(document.createTextNode(answer.slice(cursor,span.start)));
      const mark=text(target,"mark",answer.slice(span.start,span.end),"verification-mark v-"+span.verdict);
      mark.onclick=()=>$("verification-item-"+span.index)?.scrollIntoView({block:"nearest"});
      cursor=span.end;
    }
    target.append(document.createTextNode(answer.slice(cursor)));
  }
  function draw(job) {
    const previous=current?.id===job.id?current.requests?.length:0;
    if(job.requests.length&&job.requests.length!==previous)
      window.dispatchEvent(new CustomEvent("gpt-verification-usage"));
    current=job;workspace.guide("verification",false);
    $("verification-status").textContent=job.progress||states[job.status];
    const active=!terminal.has(job.status);$("verification-start").disabled=active;$("verification-cancel").hidden=!active;
    $("verification-usage").textContent=job.requests.length?"API "+job.requests.length+"회 · "+job.usage.total_tokens.toLocaleString()+" 토큰":"추가 API 0회";
    notice(!job.source_current?"답변 또는 원문 파일이 변경됐습니다. 현재 결과는 이전 검사 기준입니다.":
      job.error|| (job.unknown_requests?"일부 API 요청이 실패했거나 사용량이 미확인입니다. 로컬 대조 결과와 구분해 확인하세요.":""));
    diagnosticView.hidden=!job.diagnostic;diagnostic.replaceChildren();
    if(job.diagnostic){
      const phase={client_initialization:'클라이언트 초기화',web_verification:'웹 검증 응답',local_verification:'로컬 문서 검사',report_writing:'보고서 저장'}[job.diagnostic.phase]||'검증 준비';
      text(diagnostic,'p',phase+' · '+job.diagnostic.exception_type,'field-hint');
      text(diagnostic,'pre',job.diagnostic.frames.map(f=>f.file+':'+f.line+' · '+f.function).join('\n'));
    }
    const result=job.result;if(!result)return;
    const counts=$("verification-counts");counts.replaceChildren();
    for(const [key,count] of Object.entries(result.counts))if(count)text(counts,"span",(labels[key]||key)+" "+count,"verification-chip v-"+key);
    const container=$("verification-results");container.replaceChildren();
    const items=result.items||result.results||[];
    if(!items.length)text(container,"p","검증할 인용이나 사실 주장을 찾지 못했습니다.","field-hint");
    items.forEach((item,index)=>{
      const verdict=typeof item.verdict==="string"?item.verdict:item.verdict.verdict;
      const card=document.createElement("article");card.className="verification-card v-"+verdict;card.id="verification-item-"+index;
      text(card,"strong",labels[verdict]||verdict,"verification-verdict");
      text(card,"p",item.citation?.claim||item.claim?.claim);
      const explanation=item.explanation||item.verdict?.explanation;
      text(card,"p",explanation,"verification-explanation");
      if(item.citation?.file_ref)text(card,"small",item.citation.file_ref+" · "+(item.loc_res?.resolved_label||item.citation.locator?.raw||"위치 미지정"));
      if(item.diff_note)text(card,"p",item.diff_note,"verification-diff");
      if(item.actual_location)text(card,"p","실제 위치: "+item.actual_location);
      if(item.excerpt) {
        const block=text(card,"blockquote","");
        const quote=item.matched_quote,index=quote?item.excerpt.indexOf(quote):-1;
        if(index>=0) {block.append(document.createTextNode(item.excerpt.slice(0,index)));text(block,"mark",quote);block.append(document.createTextNode(item.excerpt.slice(index+quote.length)));}
        else block.textContent=item.excerpt;
      }
      if(item.method)text(card,"small",({deterministic:"로컬 대조",llm_verified:"AI 판정 · 인용문 대조",llm_unverified:"AI 인용문 미확인"})[item.method]||item.method);
      const model=item.routed_model||item.verdict?.routed_model,reason=item.route_reason||item.verdict?.route_reason;
      if(model)text(card,"small",model+(reason?" · "+reason:""));
      if(item.verdict?.correction)text(card,"p","정정: "+item.verdict.correction);
      for(const evidence of item.evidence?.sources||[]) {
        external(card,evidence.title||evidence.url,evidence.url);
        if(evidence.quote)text(card,"blockquote",evidence.quote);
      }
      container.append(card);
    });
    highlight(job.text,items);sourceView.hidden=!items.length;
    const reports=$("verification-report-links");reports.replaceChildren();
    for(const fmt of ["html","json"]) {const link=text(reports,"a",fmt.toUpperCase()+" 보고서");link.href=job.report_url+"?format="+fmt;}
    if(job.requests.length) {
      const details=document.createElement("div");
      for(const request of job.requests)text(details,"p",request.purpose+" · "+request.model+" · "+(request.known?(request.usage.total_tokens||0)+" 토큰":"사용량 미확인"),"field-hint");
      reports.append(ui.disclosure("모델·사용량 기록",details));
    }
  }
  async function selectJob(id) {
    const version=generation;
    const {job}=await agent.api("/api/verification/"+id);
    if(version!==generation||current?.id!==id)return;
    draw(job);
  }
  async function openJob(id) {
    if(!id)return;
    const version=++generation;source=null;clear();
    workspace.open(true,false);workspace.selectTab("verification");
    const {job}=await agent.api("/api/verification/"+id);
    if(version!==generation)return;
    if(job.chat_id&&job.message_id)source={chatId:job.chat_id,messageId:job.message_id};
    manualProject=job.project_id;
    $("verification-input").value=job.text;$("verification-input").readOnly=true;
    $("verification-mode").value=job.mode;modeNote();origin(job.project);draw(job);
    await history();
    if(version!==generation)return;
    window.dispatchEvent(new CustomEvent("gpt-verification-source",{detail:{chatId:job.chat_id,messageId:job.message_id,project:job.project}}));
  }
  $("verification-history").onchange=()=>workspace.action(()=>openJob($("verification-history").value));
  $("verification-start").onclick=()=>workspace.action(async()=>{
    const version=generation;
    clear();$("verification-start").disabled=true;
    try {
      const mode=$("verification-mode").value;
      const payload={mode,allow_api:mode!=="local"};
      if(source)Object.assign(payload,{chat_id:source.chatId,message_id:source.messageId});
      else Object.assign(payload,{text:$("verification-input").value,project_id:manualProject||workspace.projectId});
      const {job}=await agent.api("/api/verification",payload);
      if(version!==generation)return;
      draw(job);await history();
    } finally {if(version===generation&&(!current||terminal.has(current.status)))$("verification-start").disabled=false;}
  });
  $("verification-cancel").onclick=()=>workspace.action(async()=>{
    if(!current)return;
    const version=generation,id=current.id;
    const {job}=await agent.api("/api/verification/"+id+"/cancel",{});
    if(version===generation&&current?.id===id)draw(job);
  });
  $("verification-settings-form").onsubmit=event=>{
    event.preventDefault();workspace.action(async()=>{
      const value={dynamic_routing:$("verification-dynamic").checked,reasoning_effort:$("verification-effort").value,max_claims:Number($("verification-claims").value)};
      for(const [key] of modelFields)value[key]=$("verification-"+key).value;
      const data=await agent.api("/api/verification/config",value);settings=data.settings;notice("검증 모델 설정을 저장했습니다.");
    });
  };
  window.addEventListener("gpt-agent-chat",()=>{
    generation++;source=null;manualProject=null;clear();$("verification-input").value="";$("verification-input").readOnly=false;
    origin(null);history().catch(()=>{});
  });
  window.addEventListener("gpt-agent-panel-refresh",event=>{
    if(event.detail.tab==="verification") {
      if(!source&&!current)origin(workspace.projectId?{name:"현재 프로젝트",root:$("agent-root").title}:null);
      if(current)selectJob(current.id).catch(error=>notice(error.message));
      history().catch(()=>{});
    }
  });
  setInterval(async()=>{
    if(polling||!current||terminal.has(current.status))return;
    polling=true;const id=current.id,version=generation;
    try {const {job}=await agent.api("/api/verification/"+id);if(version===generation&&current?.id===id){draw(job);if(terminal.has(job.status))await history();}}
    catch(error){if(version===generation)notice(error.message);}
    finally {polling=false;}
  },1000);
  agent.ready.then(enabled=>{if(enabled)loadSettings().catch(error=>notice(error.message));});
  window.GPTVerifier={open:context=>workspace.action(()=>open(context)),openJob:id=>workspace.action(()=>openJob(id))};
})();
