"use strict";
(() => {
  const workspace = window.GPTWorkspace, api = window.GPTAgent.api, ui = window.GPTSettings;
  const $ = id => document.getElementById(id);
  const overview = $("agent-overview"), rules = $("agent-rules");
  const backendNames = {local:"로컬",sandbox:"Linux 샌드박스",container:"컨테이너"};
  let latest = null, generation = 0;
  const go = view => () => workspace.selectTab(view);

  function card(title, target) {
    const section = document.createElement("section");
    section.className = "setting-card";
    const heading = document.createElement("h4"); heading.textContent = title;
    section.append(heading); target.replaceChildren(section);
    return section;
  }
  function note(parent, text) {
    const p = document.createElement("p");
    p.className = "setting-help"; p.textContent = text; parent.append(p);
    return p;
  }
  function modeText() {
    return $("run-mode").value === "plan" ? "Plan · 계획" : "Act · 실행";
  }
  function focusMode() {
    if (window.innerWidth <= 1050) workspace.open(false);
    $("run-mode").focus();
  }
  function editProject(project) {
    window.GPTProjects.openSettings(project);
  }
  function renderOverview(data) {
    const section = card("프로젝트 개요", overview);
    if (!data) {
      note(section,"작업 공간 상단에서 프로젝트를 선택하거나 새 프로젝트를 만드세요. 프로젝트 연결 후 실행 환경과 연동을 확인할 수 있습니다.");
      section.append(ui.button("프로젝트 만들기",()=>editProject()));
      workspace.guide?.("overview",true);
      return;
    }
    const {project,git} = data, config = project.config;
    const rows = [
      ["이름",project.name,()=>editProject(project)],
      ["작업 폴더",workspace.shortPath(project),()=>editProject(project),project.root],
      ["작업 모드",modeText(),focusMode],
      ["실행 환경",backendNames[config.backend],go("policy")],
      ["인터넷",config.internet?"허용":"차단",go("policy")],
      ["Git 브랜치",git.branch || (git.head ? "분리된 HEAD" : git.stderr ? "상태 확인 필요" : config.commands ? "저장소 없음" : "명령 실행 꺼짐"),go("git")],
      ["Git 원격 저장소",git.remote_names?.join(", ") || "연결 안 됨",go("git")],
      ["GitHub",data.github_connected?"토큰 저장됨":"연결 안 됨",
        ()=>window.dispatchEvent(new CustomEvent("gpt-settings-open",{detail:{section:"integrations",integration:"github"}}))],
      ["활성 MCP 서버",data.mcp_count+"개",go("mcp")],
      ["활성 플러그인",data.plugin_count+"개",go("plugins")],
      ["완료 검사",config.check_command?.join(" ") || "설정 없음",()=>workspace.selectTab("policy").then(()=>$("project-policy-check-executable")?.focus())],
      ["근거 수준",config.evidence_level==="strict"?"항상 엄격":"자동",go("policy")],
      ["이전 대화 검색",config.memory?"프로젝트 기억 사용":"꺼짐",go("memory")],
    ];
    const list = document.createElement("dl"); list.className = "workspace-facts";
    for (const [label,value,click,title] of rows) {
      const term = document.createElement("dt"); term.textContent = label;
      const description = document.createElement("dd");
      const item = ui.button(value || "—",click);
      item.setAttribute("aria-label",label+": "+item.textContent);
      if (title) item.title = title;
      if (label === "작업 모드") item.dataset.workspaceMode = "";
      description.append(item); list.append(term,description);
    }
    section.append(list);
  }
  async function load(view, id) {
    const ticket = ++generation;
    const target = view === "rules" ? rules : overview;
    if (!id) {
      latest = null;
      if (view === "overview") renderOverview(null);
      else note(card("지침·저장소 규칙",rules),"프로젝트를 선택하면 공통 지침과 저장소 규칙을 확인할 수 있습니다.");
      return;
    }
    const base = "?project_id=" + encodeURIComponent(id);
    if (view === "overview") {
      if (latest?.project.id !== id) note(card("프로젝트 개요",target),"프로젝트를 확인하는 중…");
      const data = await api("/api/projects/overview" + base);
      if (ticket !== generation || id !== workspace.projectId || workspace.tab !== view) return;
      latest = data;
      renderOverview(data);
      return;
    }
    const [data,result] = await Promise.all([api("/api/projects"+base),api("/api/projects/rules"+base)]);
    if (ticket !== generation || id !== workspace.projectId || workspace.tab !== view) return;
    const project = data.projects.find(project=>project.id===id);
    const section = card("지침·저장소 규칙",rules);
    const instructions = note(section,project?.instructions || "저장한 공통 지침이 없습니다.");
    instructions.classList.add("workspace-preserve-lines");
    if (project) section.append(ui.button("공통 지침 편집",()=>editProject(project)));
    const heading = document.createElement("h4"); heading.textContent = "저장소 루트의 규칙"; section.append(heading);
    workspace.guide?.("rules",!project?.instructions&&!result.rules.length);
    if (!result.rules.length) note(section,"루트에 AGENTS.md 또는 CLAUDE.md를 추가하면 에이전트가 규칙을 읽습니다.");
    for (const rule of result.rules) {
      const button = ui.button(rule.path+(rule.truncated?" · 일부 표시":""),async()=>{
        await workspace.selectTab("files"); await workspace.action(()=>workspace.readFile(rule.path));
      });
      section.append(button);
    }
  }
  $("run-mode").addEventListener("change",()=>{
    const button = overview.querySelector("[data-workspace-mode]");
    if (button) { button.textContent = modeText(); button.setAttribute("aria-label","작업 모드: "+modeText()); }
  });
  window.addEventListener("gpt-agent-panel-refresh",({detail})=>{
    if (detail.tab === "overview" || detail.tab === "rules")
      workspace.action(()=>load(detail.tab,detail.projectId));
  });
})();
