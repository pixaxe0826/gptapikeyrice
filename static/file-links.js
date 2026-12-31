"use strict";
(() => {
  const verified=new WeakMap(),cache=new Map();
  let previewVersion=0;
  const local=href=>typeof href==="string"&&!!href&&!href.startsWith("#")&&!href.startsWith("//")&&
    !/^www\./i.test(href)&&
    !/^\/\?chat_id=[a-f0-9-]{36}(?:&message_id=[a-f0-9-]{36})?$/i.test(href)&&
    (!/^[a-z][a-z0-9+.-]*:/i.test(href)||/^file:/i.test(href)||/^[a-z]:[\\/]/i.test(href))&&
    !/^\/api\//.test(href.replace(/^\/api\/files\/download\?/,"local-file?"));
  // Keep bare paths such as src/black/__init__.py intact before parsing emphasis.
  const barePath = /(?:[\w.-]+\/)+(?=[\w./-]*__)[\w.-]+\.[a-z0-9]{1,12}(?=$|[\s:),.;\]#])/i;
  const parser = new marked.Marked({extensions: [{
    name:"bareProjectPath",level:"inline",
    start(text) { return text.search(barePath); },
    tokenizer(text) {
      const match=barePath.exec(text);
      if(match?.index===0)return {type:"bareProjectPath",raw:match[0]};
    },
    renderer(token) { return "<code>"+token.raw+"</code>"; },
  }]});
  function parse(source) {
    const references=new Map();
    const html=parser.parse(source,{gfm:true,breaks:false,walkTokens(token){
      if(token.type==="link"&&local(token.href)) {
        const id="#gpt-file-"+crypto.randomUUID();
        references.set(id,token.href);token.href=id;
      }
    }});
    return {html,references};
  }
  function resolve(context,targets) {
    const promises=new Map(),fresh=[],now=Date.now();
    for(const target of new Set(targets)) {
      const key=JSON.stringify([context.chatId,context.messageId,target]);
      const old=cache.get(key);
      if(old&&old.expires>now) {promises.set(target,old.promise);continue;}
      let done;
      const promise=new Promise(resolve=>{done=resolve;});
      const entry={promise,expires:now+30000};
      cache.set(key,entry);promises.set(target,promise);fresh.push({target,done,key,entry});
    }
    if(fresh.length)window.GPTAgent.api("/api/files/resolve-links",{
      chat_id:context.chatId,message_id:context.messageId,targets:fresh.map(item=>item.target),
    }).then(result=>{
      for(const item of fresh) {
        const value=result.links.find(link=>link.target===item.target)||{status:"unavailable"};
        item.entry.expires=Date.now()+(value.status==="available"?30000:2000);
        item.done(value);
      }
    }).catch(()=>{
      for(const item of fresh){cache.delete(item.key);item.done({status:"unavailable"});}
    });
    return promises;
  }
  function bind(target,context,references) {
    const candidates=[],claimed=new Set();
    for(const node of target.querySelectorAll("a")) {
      const href=node.getAttribute("href")||"";
      const value=references.get(href)||href;
      if(!references.has(href)&&!local(value))continue;
      candidates.push({node,value,inline:false});claimed.add(node);
      node.removeAttribute("href");node.title="파일 연결 확인 중";
    }
    for(const node of target.querySelectorAll("code")) {
      if(node.closest("pre,a"))continue;
      const value=node.textContent.trim();
      if(value.length<4096&&!/[\r\n]/.test(value)&&/\.[a-z0-9]{1,12}(?:#.*)?$/i.test(value)&&local(value))
        candidates.push({node,value,inline:true});
    }
    const selected=candidates.slice(0,60),promises=resolve(context,selected.map(item=>item.value));
    for(const item of selected)promises.get(item.value).then(file=>{
      if(!item.node.isConnected)return;
      if(file.status!=="available") {
        if(!item.inline) {
          item.node.classList.add("file-link-unavailable");
          item.node.title=({missing:"작업 폴더에 파일이 없습니다.",blocked:"이 파일에는 접근할 수 없습니다.",invalid:"파일 경로를 확인하세요."})[file.status]||"파일 연결을 확인할 수 없습니다.";
          item.node.setAttribute("aria-disabled","true");
        }
        return;
      }
      let anchor=item.node;
      if(item.inline) {
        anchor=document.createElement("a");item.node.before(anchor);anchor.append(item.node);
      }
      const href="/api/files/download?"+new URLSearchParams({project_id:file.project_id,path:file.path});
      anchor.href=href;anchor.classList.add("file-reference-link");anchor.removeAttribute("target");
      anchor.title=file.project_name+" / "+file.path+" · 파일 미리보기";
      verified.set(anchor,{...file,chat_id:context.chatId,message_id:context.messageId});
    });
    return claimed;
  }
  const preview=document.createElement("section");preview.id="agent-reference-preview";preview.hidden=true;
  preview.innerHTML='<div class="agent-reference-heading"><strong id="agent-reference-name"></strong><button id="agent-reference-close" type="button" aria-label="파일 미리보기 닫기">×</button></div><div class="agent-reference-toolbar"><small id="agent-reference-origin"></small><a id="agent-reference-download">다운로드</a></div><small id="agent-reference-note"></small><div id="agent-reference-content"></div>';
  document.getElementById("agent-files").prepend(preview);
  const $=id=>document.getElementById(id);
  $("agent-reference-close").onclick=()=>{previewVersion++;preview.hidden=true;};
  async function openFile(file) {
    const workspace=window.GPTWorkspace;
    if(workspace.chatId!==file.chat_id)return;
    const version=++previewVersion;
    workspace.open(true,false);workspace.selectTab("files");preview.hidden=false;
    $("agent-reference-name").textContent=file.path;
    $("agent-reference-origin").textContent=file.project_name;
    $("agent-reference-note").textContent="파일 읽는 중";
    $("agent-reference-content").replaceChildren();
    $("agent-reference-download").href="/api/files/download?"+new URLSearchParams({project_id:file.project_id,path:file.path});
    try {
      const data=await window.GPTAgent.api("/api/files/read?"+new URLSearchParams({project_id:file.project_id,path:file.path,limit:"2000"}));
      if(version!==previewVersion||workspace.chatId!==file.chat_id)return;
      const content=$("agent-reference-content");
      content.className=/\.(md|markdown)$/i.test(file.path)?"markdown":"";
      if(content.className&&window.GPTFileLinks.renderPreview)window.GPTFileLinks.renderPreview(content,data.content);
      else {const pre=document.createElement("pre");pre.textContent=data.content;content.replaceChildren(pre);}
      $("agent-reference-note").textContent=[data.redacted?"비밀값 가림":"",data.truncated?"일부 내용 표시 · 전체 파일은 다운로드":"읽기 전용"].filter(Boolean).join(" · ");
      preview.scrollIntoView({block:"nearest"});
    } catch(error) {
      if(version===previewVersion&&workspace.chatId===file.chat_id)$("agent-reference-note").textContent=error.message;
    }
  }
  document.addEventListener("click",event=>{
    const anchor=event.target.closest("a"),file=anchor&&verified.get(anchor);
    if(!file||event.button!==0||event.ctrlKey||event.metaKey||event.shiftKey||event.altKey)return;
    event.preventDefault();openFile(file);
  });
  window.addEventListener("gpt-agent-chat",()=>{previewVersion++;preview.hidden=true;});
  window.addEventListener("gpt-agent-event",event=>{
    if(event.detail.event.type==="tool.result"&&["write_file","apply_patch"].includes(event.detail.event.data.name))cache.clear();
  });
  window.GPTFileLinks={parse,bind};
})();
