"use strict";
(() => {
  const workspace=window.GPTWorkspace, ui=window.GPTSettings;
  const examples={
    files:["파일","프로젝트 파일을 열고 편집합니다. 올리거나 에이전트에게 파일을 만들게 하면 목록에 표시됩니다.",
      "README.md를 만들어 줘.","프로젝트의 주요 파일을 설명해 줘."],
    changes:["변경","에이전트와 직접 편집으로 바뀐 파일이 표시됩니다. 파일을 선택하면 diff를 확인할 수 있습니다.",
      "현재 변경 사항을 파일별로 검토해 줘.","이 파일을 수정하고 변경 사항을 설명해 줘."],
    preview:["미리보기","프로젝트의 HTML을 열고 브라우저에서 검사합니다. HTML 파일을 먼저 만들거나 올리세요.",
      "간단한 HTML 페이지를 만들어 미리보기로 열어 줘.","페이지를 열어 브라우저 콘솔 오류를 확인해 줘."],
    checkpoints:["체크포인트","이 대화에서 에이전트가 파일을 수정하면 되돌리기 지점이 생깁니다.",
      "README를 수정하고 변경 내용을 알려 줘.","이 대화에서 수정한 파일을 정리해 줘."],
    activity:["진행·승인","작업을 시작하면 진행 상황이 표시됩니다. 승인이 필요한 작업은 대화와 여기에 표시됩니다.",
      "이 프로젝트의 구조를 조사하고 다음 작업을 계획해 줘.","파일을 수정하기 전에 어떤 작업을 할지 알려 줘."],
    commands:["명령","프로젝트에서 실행한 명령과 결과가 표시됩니다.",
      "프로젝트의 테스트를 실행해 줘.","실행 환경과 설치된 도구 버전을 확인해 줘."],
    git:["Git·PR","Git 저장소를 연결하면 브랜치와 변경 내용을 확인하고 PR을 관리할 수 있습니다.",
      "변경 사항을 커밋하고 PR 만들어 줘.","현재 Git 브랜치와 작업 트리 상태를 알려 줘."],
    overview:["개요","프로젝트를 선택하면 실행 환경, Git과 연동 상태를 한 곳에서 확인합니다.",
      "현재 프로젝트의 실행 환경을 알려 줘.","연결된 도구와 설정을 요약해 줘."],
    rules:["지침·저장소 규칙","프로젝트 공통 지침과 AGENTS.md 또는 CLAUDE.md를 확인합니다.",
      "이 프로젝트의 저장소 지침을 확인해 줘.","프로젝트 작업 규칙의 초안을 작성해 줘."],
    policy:["권한·실행 환경","프로젝트를 연결하면 도구 권한, 훅, 완료 검사를 지정할 수 있습니다.",
      "이 프로젝트에 맞는 완료 검사 명령을 추천해 줘.","어떤 작업에 승인이 필요한지 알려 줘."],
    mcp:["MCP 서버","연결한 MCP 서버의 도구를 에이전트에서 사용할 수 있습니다.",
      "이 프로젝트의 MCP 도구를 알려 줘.","MCP 서버가 연결됐는지 확인해 줘."],
    plugins:["플러그인","설치하고 켠 플러그인의 명령과 스킬을 사용할 수 있습니다.",
      "현재 사용할 수 있는 플러그인 스킬을 알려 줘.","이 프로젝트에 등록된 명령을 설명해 줘."],
    memory:["메모리","저장된 프로젝트 결정과 사용자 선호를 다음 대화에서 참고합니다. 추가하거나 에이전트에게 기억해 달라고 요청하세요.",
      "이 프로젝트는 Python 3.12를 사용한다고 기억해 줘.","이 프로젝트에서 기억한 결정을 알려 줘."],
    verification:["검증","텍스트나 답변의 로컬 인용과 웹 주장을 확인합니다. 답변의 검증 버튼에서 원문을 가져올 수 있습니다.",
      "답변의 인용문이 실제 파일 내용과 일치하는지 확인해 줘.","파일 경로와 줄 번호를 근거로 답변해 줘."],
  };
  function compose(text) {
    const input=document.getElementById("prompt");
    if (input.readOnly) {workspace.notice("보관된 대화를 복원하거나 새 대화에서 요청하세요.");return;}
    const insertion=input.value.trim()?input.value.trimEnd()+"\n"+text:text;
    if(window.innerWidth<=1050)workspace.open(false);
    input.value=insertion;input.focus();
    input.setSelectionRange(input.value.length,input.value.length);
    input.dispatchEvent(new Event("input",{bubbles:true}));
  }
  function guide(view, show) {
    const section=document.getElementById("agent-"+view);
    if (!section) return;
    let panel=section.querySelector(":scope > .workspace-guide");
    if(!show) {if(panel)panel.hidden=true;return;}
    if(panel) {panel.hidden=false;return;}
    const [label,help,...requests]=examples[view];
    panel=document.createElement("section");panel.className="setting-card workspace-guide";
    const heading=document.createElement("h4");heading.textContent=label;
    const purpose=document.createElement("p");purpose.className="setting-help";purpose.textContent=help;
    const actions=document.createElement("div");actions.className="setting-actions";
    requests.forEach(text=>actions.append(ui.button(text,()=>compose(text))));
    panel.append(heading,purpose,actions);section.prepend(panel);
  }
  window.GPTWorkspace.guide=guide;
  window.GPTWorkspace.compose=compose;
  window.addEventListener("gpt-agent-panel-refresh",({detail})=>{
    if (!detail.projectId && examples[detail.tab]) guide(detail.tab,true);
  });
})();
