"use strict";
(() => {
  const workspace=window.GPTWorkspace,agent=window.GPTAgent;
  const content=document.createElement("div");content.id="verification-evidence-content";
  const permission=document.createElement("p");permission.className="field-hint";
  const status=document.createElement("p");status.className="field-hint";status.setAttribute("role","status");
  const list=document.createElement("div"),preview=document.createElement("article");preview.className="evidence-preview";preview.hidden=true;
  const more=document.createElement("button");more.textContent="이전 기록 더 보기";more.hidden=true;
  content.append(permission,status,list,more,preview);
  const section=window.GPTSettings.disclosure("근거 기록",content);
  section.id="verification-evidence";
  const summary=section.firstElementChild;
  document.getElementById("verification-input").closest("label").after(section);
  const kinds={local_document:"로컬 원문",local_change:"파일 변경",command:"실행 결과",web_page:"웹 본문",
    web_search:"검색 요약 · 원문 미확인",web_error:"웹 오류",image:"화면 캡처",operation:"도구 작업",chat_message:"대화 원문"};
  let generation=0,previewSeq=0,context=null,audit=null,focus=null,nextOffset=null;
  function node(parent,tag,value,className="") {const n=document.createElement(tag);n.textContent=value;n.className=className;parent.append(n);return n;}
  function reset() {list.replaceChildren();preview.replaceChildren();preview.hidden=true;status.textContent="";summary.textContent="근거 기록";more.hidden=true;nextOffset=null;}
  async function showSource(id,version=generation,quoteKey=null) {
    const request=++previewSeq;
    const {source}=await agent.api("/api/evidence/"+id);
    if(version!==generation||request!==previewSeq)return;
    preview.replaceChildren();preview.hidden=false;if(content.hidden)summary.click();
    node(preview,"strong",source.title);
    const m=source.metadata;
    if(source.kind==='chat_message')node(preview,'small',m.submitted_at?'발언 제출 · '+new Date(m.submitted_at).toLocaleString('ko-KR'):'발언 시각 미상 · 채팅 저장 시각으로 추정하지 않음');
    node(preview,"small",(kinds[source.kind]||source.kind)+" · "+(m.locator||m.tool)+" · "+new Date(source.created_at).toLocaleString("ko-KR"));
    if(m.origin==="agent_generated")node(preview,"p","에이전트가 생성한 자료 · 외부 사실은 원 출처도 확인하세요.","field-hint");
    if(source.file_current===false)node(preview,"p","원문이 변경됐거나 현재 읽을 수 없습니다. 아래는 조회 당시 원문입니다.","verification-warning");
    if(source.kind==='chat_message'&&m.chat_id&&m.message_id) {
      const link=node(preview,'a','대화에서 열기');link.href='/?chat_id='+encodeURIComponent(m.chat_id)+'&message_id='+encodeURIComponent(m.message_id);
      link.addEventListener('click',event=>{if(event.ctrlKey||event.metaKey)return;event.preventDefault();window.dispatchEvent(new CustomEvent('gpt-open-source',{detail:{chat_id:m.chat_id,message_id:m.message_id}}));});
    }
    if(m.url) {
      const url=new URL(m.url);
      if(["http:","https:"].includes(url.protocol)) {
        const link=node(preview,"a","사이트 원문");link.href=m.url;link.target="_blank";link.rel="noopener noreferrer";
      }
    }
    if(source.kind==="image"&&m.artifact_id) {
      const img=document.createElement("img");img.src="/api/artifacts/"+encodeURIComponent(m.artifact_id);
      img.alt="조회 당시 화면";img.loading="lazy";img.style.maxWidth="100%";preview.append(img);
      node(preview,"small","시각 판독 자료 · 텍스트 인용 대조는 미실행");
    }
    if(source.kind==="local_document"&&m.path) {
      const link=node(preview,"a","현재 원본 내려받기");
      link.href="/api/files/download?project_id="+encodeURIComponent(source.project_id)+"&path="+encodeURIComponent(m.path);
    }
    const references=(audit?.items||[]).filter(item=>item.id===id&&item.quote&&(!quoteKey||item.quote_key===quoteKey));
    const quotes=references.map(item=>item.quote);
    if(references[0])node(preview,"small","인용 위치 · "+references[0].locator);
    const body=node(preview,"pre","");const quoteText=quotes[0],start=quoteText?source.snapshot.indexOf(quoteText):-1;
    if(start>=0) {body.append(document.createTextNode(source.snapshot.slice(0,start)));node(body,"mark",quoteText);body.append(document.createTextNode(source.snapshot.slice(start+quoteText.length)));}
    else body.textContent=source.snapshot;
    node(preview,"small","원문 SHA-256 · "+source.snapshot_hash);
    preview.scrollIntoView({block:"nearest"});
  }
  function drawSources(sources,version) {
    for(const source of sources) {
      const button=node(list,"button",source.title+" · "+(source.metadata.locator||kinds[source.kind]||source.kind),"evidence-source");
      button.type="button";button.dataset.evidenceId=source.id;
      button.onclick=()=>workspace.action(()=>showSource(source.id,version));
    }
  }
  async function load(value) {
    const version=++generation;context=value;reset();
    permission.textContent=value.project?"작업 폴더 자동 연결 · "+value.project.name:"";
    permission.title=value.project?.root||"";
    if(value.pending&&focus){
      const item=focus;focus=null;audit=null;
      status.textContent="작업 중 기록한 근거입니다.";
      await showSource(item.id,version,item.quoteKey);
      return;
    }
    if(!value.chatId||!value.messageId){status.textContent="직접 입력한 검사입니다.";return;}
    const data=await agent.api("/api/evidence?chat_id="+encodeURIComponent(value.chatId)+"&message_id="+encodeURIComponent(value.messageId));
    if(version!==generation)return;
    audit=data;nextOffset=data.next_offset??null;more.hidden=nextOffset===null;
    summary.textContent="근거 기록 · "+data.total+"개";
    status.textContent=!data.recorded?"이 답변에는 구조화된 근거 연결 기록이 없습니다.":
      data.level === "auto" ? (data.answer_current ? "이 작업의 근거를 자동으로 연결했습니다." : "답변이 변경되었습니다.") :
      (data.answer_current?"답변 연결 확인":"답변 변경됨")+" · 인용 대조 "+data.items.filter(i=>i.quote_matches_snapshot).length+"개"+
      (data.quote_mismatches?" · 인용 불일치 "+data.quote_mismatches+"개":"")+
      (data.stale_files?" · 원문 변경 "+data.stale_files+"개":"")+
      (data.unverified_sections?" · 미확인 문단 "+data.unverified_sections+"개":"")+" · 의미 판단은 AI 검증";
    drawSources(data.sources,version);
    if(focus){const item=focus;focus=null;await showSource(item.id,version,item.quoteKey);}
  }
  more.onclick=()=>workspace.action(async()=>{
    if(!context||nextOffset===null)return;
    const version=generation;
    const data=await agent.api("/api/evidence?chat_id="+encodeURIComponent(context.chatId)+"&message_id="+encodeURIComponent(context.messageId)+"&offset="+nextOffset);
    if(version!==generation)return;
    nextOffset=data.next_offset??null;more.hidden=nextOffset===null;drawSources(data.sources,version);
  });
  window.addEventListener("gpt-verification-source",event=>workspace.action(()=>load(event.detail)));
  window.addEventListener("gpt-agent-chat",()=>{generation++;context=null;audit=null;focus=null;permission.textContent="";reset();});
  window.GPTEvidence={openSource:(id,origin,quoteKey)=>workspace.action(async()=>{
    const version=++generation;
    const {source}=await agent.api("/api/evidence/"+id);
    if(version!==generation)return;
    focus={id,quoteKey};
    await window.GPTVerifier.open(origin||source.answer_context);
  })};
})();
