"use strict";
(() => {
  const input=document.getElementById("prompt"), mode=document.getElementById("run-mode");
  const composer=document.getElementById("composer"), api=window.GPTAgent.api;
  const palette=document.createElement("div"), list=document.createElement("div"), status=document.createElement("p");
  palette.className="command-palette settings-surface";palette.hidden=true;
  list.id="command-palette-options";list.role="listbox";list.setAttribute("aria-label","명령과 기능");
  status.className="setting-help";status.role="status";
  palette.append(status,list); composer.before(palette);
  input.setAttribute("aria-haspopup","listbox");input.setAttribute("aria-controls",list.id);
  const groupLabels={execution:"명령 환경",git:"Git",github:"GitHub",browser:"미리보기",web:"웹 검색",
    recall:"이전 대화와 기억",verification:"검증",lsp:"LSP·진단",mcp:"MCP 서버",skills:"플러그인 스킬"};
  const requests={execution:"이 프로젝트의 실행 환경을 확인해 줘.",git:"현재 브랜치와 변경 사항을 확인해 줘.",
    github:"이 프로젝트의 GitHub PR과 체크 상태를 보여 줘.",browser:"웹 페이지를 미리보기로 열어 줘.",
    web:"관련 웹 출처를 찾고 요약해 줘.",recall:"이 프로젝트의 이전 대화에서 관련 결정을 찾아 줘.",
    verification:"답변에 포함된 로컬 인용을 검증해 줘.",lsp:"이 프로젝트의 주요 코드 파일에 대한 LSP 진단과 심볼을 확인해 줘.",mcp:"이 프로젝트에 연결된 MCP 도구를 알려 줘.",skills:"사용할 수 있는 플러그인 스킬을 알려 줘."};
  let items=[], active=0, generation=0, data=null, key=null;
  function close() {
    palette.hidden=true;
    input.removeAttribute("aria-activedescendant");
  }
  function highlight(scroll=false) {
    [...list.children].forEach((option,index)=>option.setAttribute("aria-selected",String(active===index)));
    const selected=list.children[active];
    if (!selected) {input.removeAttribute("aria-activedescendant");return;}
    input.setAttribute("aria-activedescendant",selected.id);
    if (scroll) selected.scrollIntoView({block:"nearest"});
  }
  function pick(index) {
    const row=items[index];if(!row)return;
    close();input.value=row.insert;input.focus();
    input.dispatchEvent(new Event("input",{bubbles:true}));
  }
  function draw(query) {
    items=[...data.commands,...Object.entries(data.groups).map(([id,description])=>({
      id,label:groupLabels[id]||id,description,insert:requests[id],
    }))].filter(row=>row.insert && [row.id,row.label,row.description].some(value=>value.toLowerCase().includes(query))).slice(0,70);
    active=0;
    list.replaceChildren(...items.map((row,index)=>{
      const button=document.createElement("button");
      button.type="button";button.role="option";button.id="command-palette-item-"+index;button.tabIndex=-1;
      const name=document.createElement("strong");name.textContent=row.label;
      const description=document.createElement("small");description.textContent=row.description;
      button.append(name,description);button.onmousedown=event=>event.preventDefault();button.onclick=()=>pick(index);
      return button;
    }));
    status.textContent=items.length?"명령과 기능 · 방향키로 선택 · Enter로 삽입":"일치하는 명령이나 기능이 없습니다.";
    highlight();
  }
  async function suggest() {
    const match=input.value.match(/^\/([^\s]*)$/);
    if (!match || input.readOnly || document.activeElement!==input) {++generation;close();return;}
    const project=window.GPTWorkspace.projectId, next=(project||"")+":"+mode.value;
    const ticket=++generation;
    palette.hidden=false;
    if (!data||key!==next) {
      list.replaceChildren(); items=[]; status.textContent="명령과 기능을 불러오는 중…";
      const params=new URLSearchParams({mode:mode.value});
      if(project)params.set("project_id",project);
      try {
        const result=await api("/api/agent/catalog?"+params);
        if(ticket!==generation)return;
        data=result;key=next;
      } catch(error) {if(ticket===generation)status.textContent=error.message;return;}
    }
    draw(match[1].toLowerCase());
  }
  input.addEventListener("input",suggest);
  input.addEventListener("focus",suggest);
  input.addEventListener("blur",()=>{++generation;close();});
  input.addEventListener("keydown",event=>{
    if(palette.hidden||event.isComposing)return;
    if(!["ArrowDown","ArrowUp","Enter","Escape"].includes(event.key)||event.shiftKey)return;
    event.preventDefault();event.stopImmediatePropagation();
    if(event.key==="Escape"){++generation;close();return;}
    if(!items.length)return;
    if(event.key==="Enter")pick(active);
    else {
      active=(active+(event.key==="ArrowDown"?1:-1)+items.length)%items.length;
      highlight(true);
    }
  },true);
  function reset(){data=null;key=null;++generation;close();}
  window.addEventListener("gpt-agent-chat",reset);
  window.addEventListener("gpt-projects-changed",reset);
  mode.addEventListener("change",reset);
  window.addEventListener("gpt-agent-panel-refresh",event=>{
    if(["mcp","plugins","policy"].includes(event.detail.tab))reset();
  });
})();
