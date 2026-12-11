"use strict";
(() => {
  const agent = window.GPTAgent, workspace = window.GPTWorkspace, ui = window.GPTSettings;
  const git = document.getElementById("agent-git");
  const original = document.createElement("div");
  original.append(...git.childNodes);
  const nav = document.createElement("nav");
  nav.className = "settings-subnav settings-surface";
  nav.setAttribute("aria-label", "Git 보기");
  const local = ui.button("로컬 Git", () => show(false));
  const pull = ui.button("PR", () => show(true));
  nav.append(local, pull);
  git.append(nav, original);
  const panel = document.createElement("section");
  panel.className = "settings-surface";
  panel.hidden = true;
  panel.innerHTML = `
    <div class="setting-card">
      <div class="setting-heading"><h4>풀 리퀘스트</h4><button type="button" id="pr-refresh">새로고침</button></div>
      <p id="pr-repo" class="setting-help"></p>
      <label class="setting-field">상태<select id="pr-state"><option value="open">열림</option><option value="closed">닫힘</option><option value="all">전체</option></select></label>
      <div id="pr-list" class="setting-fields-stack"></div>
      <button type="button" id="pr-more" hidden>PR 더 보기</button>
      <p id="pr-status" class="setting-status" role="status"></p>
    </div>
    <form id="pr-create" class="setting-card" hidden>
      <div class="setting-heading"><h4>현재 브랜치에서 PR 만들기</h4><button type="button" id="pr-draft">제목·설명 초안 생성</button></div>
      <label class="setting-field">대상 브랜치<input name="base" value="main" required></label>
      <label class="setting-field">제목<input name="title" maxlength="256" required></label>
      <label class="setting-field">설명<textarea name="body" rows="4" maxlength="30000"></textarea></label>
      <label class="setting-switch-row">초안 PR로 열기<input name="draft" type="checkbox" role="switch"></label>
      <div class="setting-actions"><button data-variant="primary" type="submit">PR 만들기</button></div>
    </form>
    <div id="pr-detail" class="setting-card" hidden></div>`;
  git.append(panel);
  const $ = id => document.getElementById(id);
  const status = $("pr-status"), create = $("pr-create"), detail = $("pr-detail");
  let view = false, generation = 0, branch = null, next = null, selected = null, project = null;
  function show(open) {
    view = open; panel.hidden = !open; original.hidden = open;
    local.setAttribute("aria-current", String(!open));
    pull.setAttribute("aria-current", String(open));
    if (open) action(() => list());
  }
  async function action(work) {
    status.textContent = "";
    status.dataset.error = "false";
    try { return await work(); }
    catch (error) { status.textContent = error.message; status.dataset.error = "true"; return null; }
  }
  function read(query) {
    if (!workspace.projectId) throw Error("프로젝트를 먼저 연결하세요.");
    return agent.api("/api/github/pr?" + new URLSearchParams({project_id:workspace.projectId, ...query}));
  }
  function write(body) {
    return agent.api("/api/github/pr", {project_id:workspace.projectId, ...body});
  }
  function node(parent, tag, text, className) {
    const element = document.createElement(tag);
    element.textContent = text;
    if (className) element.className = className;
    parent.append(element);
    return element;
  }
  function checkText(result) {
    const checks = result.checks?.checks?.check_runs || [];
    const conclusion = result.checks?.status_summary?.state;
    return [conclusion, checks.length ? checks.filter(row => row.conclusion === "success").length + "/" + checks.length + " 통과" : ""]
      .filter(Boolean).join(" · ") || "체크 없음";
  }
  async function list(page = 1) {
    const ticket = ++generation;
    if (page === 1) {
      $("pr-list").replaceChildren(); detail.hidden = true; selected = null; create.hidden = true;
      $("pr-more").hidden = true;
    }
    status.textContent = "PR 불러오는 중…";
    const data = await read({view:"list",page,state:$("pr-state").value});
    if (ticket !== generation) return;
    branch = data.branch;
    next = data.next_page;
    $("pr-repo").textContent = data.repo + (branch ? " · 현재 브랜치 " + branch : " · 현재 브랜치 없음");
    create.hidden = !branch;
    $("pr-more").hidden = !next;
    status.textContent = data.prs.length ? "" : "이 상태의 PR이 없습니다.";
    for (const pr of data.prs) {
      const entry = node($("pr-list"),"div","","setting-fields-stack");
      entry.append(ui.button(`#${pr.number} ${pr.title}`, () => action(() => open(pr.number))));
      const summary = node(entry,"small",[pr.draft ? "초안" : pr.merged_at ? "병합됨" : pr.state === "open" ? "열림" : "닫힘", "체크·리뷰 확인 중…"].join(" · "),"setting-help");
      read({view:"summary",number:pr.number}).then(result => {
        const reviews = result.reviews?.data || [];
        summary.textContent = [summary.textContent.split(" · ")[0],
          result.errors?.checks ? "체크 조회 실패" : checkText(result),
          result.errors?.reviews ? "리뷰 조회 실패" : "리뷰 " + reviews.length + "건"].join(" · ");
      }).catch(() => {summary.textContent = summary.textContent.replace("체크·리뷰 확인 중…","체크·리뷰 조회 실패");});
    }
  }
  function patches(container, result, number) {
    for (const file of result?.data || []) {
      const box = node(container,"section","","setting-fields-stack");
      node(box,"strong",file.filename + " · +" + file.additions + " −" + file.deletions);
      node(box,"pre",file.patch || "GitHub에서 이 변경의 패치를 제공하지 않았습니다.","agent-log");
    }
    if (result?.next_page) {
      const more = ui.button("변경 파일 더 보기", () => action(async () => {
        const response = await read({view:"files",number,page:result.next_page});
        if (selected !== number) return;
        more.remove(); patches(container,response,number);
      }));
      container.append(more);
    }
  }
  async function confirmed(body, title, message, label) {
    const projectId = workspace.projectId;
    const {approval} = await write(body);
    if (!await ui.confirm(title,message,label)) return null;
    if (projectId !== workspace.projectId) throw Error("프로젝트가 변경되었습니다.");
    return write({...body,approval});
  }
  async function open(number) {
    const ticket = ++generation;
    status.textContent = "PR 상세 정보 불러오는 중…";
    const data = await read({view:"detail",number});
    if (ticket !== generation) return;
    selected = number;
    const {pr} = data, head = pr.head.sha;
    detail.replaceChildren(); detail.hidden = false;
    node(detail,"h4",`#${pr.number} ${pr.title}`);
    node(detail,"p",`${pr.head.ref} → ${pr.base.ref} · ${head.slice(0,12)}`,"setting-help");
    node(detail,"p",pr.body || "설명이 없습니다.");
    if (Object.values(data.errors || {}).length)
      node(detail,"p",Object.values(data.errors).join(" · "),"setting-status").dataset.error = "true";
    node(detail,"h4","체크");
    node(detail,"p",checkText(data),"setting-help");
    for (const row of data.checks?.checks?.check_runs || [])
      node(detail,"p",row.name + " · " + (row.conclusion || row.status),"setting-help");
    for (const [label, entries] of [["리뷰",data.reviews?.data],["댓글",data.comments?.data]]) {
      node(detail,"h4",label);
      if (!entries?.length) node(detail,"p","기록이 없습니다.","setting-help");
      for (const entry of entries || [])
        node(detail,"p",[(entry.user?.login || "사용자"), entry.state, entry.body].filter(Boolean).join(" · "));
    }
    node(detail,"h4","변경 파일");
    const files = node(detail,"div","","setting-fields-stack");
    patches(files,data.files,number);
    const actions = node(detail,"div","","setting-actions");
    const method = document.createElement("select");
    method.setAttribute("aria-label","병합 방식");
    for (const [value,label] of [["merge","병합 커밋"],["squash","스쿼시"],["rebase","리베이스"]])
      method.add(new Option(label,value));
    const merge = ui.button("병합", () => action(async () => {
      const result = await confirmed({action:"merge",number,expected_head:head,method:method.value},
        "PR 병합", `#${number} · 헤드 ${head.slice(0,12)} · ${method.selectedOptions[0].textContent}`,"병합");
      if (result) {
        if (!result.data?.merged) throw Error(result.data?.message || "GitHub가 PR을 병합하지 않았습니다.");
        await list();
      }
    }), "danger");
    if (pr.state === "open" && !pr.draft) actions.append(method, merge);
    const review = ui.button("이 PR 리뷰", () => action(async () => {
      review.disabled = true;
      try {
        const {run} = await write({action:"review",number,expected_head:head});
        status.textContent = "Plan 모드에서 리뷰 초안 작성 중…";
        while (ticket === generation) {
          const {run:progress} = await agent.api("/api/runs/"+encodeURIComponent(run.id));
          if (progress.status === "completed") {
            status.textContent = "초안 작성 완료";
            const field = node(detail,"label","리뷰 초안","setting-field");
            const draft = document.createElement("textarea");
            draft.rows = 6; draft.value = progress.content; field.append(draft);
            detail.append(ui.button("리뷰 게시", () => action(async () => {
              const result = await confirmed({action:"publish_review",number,expected_head:head,body:draft.value},
                "GitHub에 리뷰 게시", `PR #${number}에 편집한 리뷰를 게시할까요?`,"게시");
              if (result) await open(number);
            }), "primary"));
            return;
          }
          if (["failed","cancelled","budget_exhausted","recovery_required"].includes(progress.status))
            throw Error(progress.note || "리뷰 초안을 완료하지 못했습니다.");
          await new Promise(resolve => setTimeout(resolve,800));
        }
      } finally {review.disabled = false;}
    }));
    actions.append(review);
    status.textContent = "";
    detail.scrollIntoView({block:"start"});
  }
  $("pr-state").onchange = () => action(() => list());
  $("pr-refresh").onclick = () => action(() => list());
  $("pr-more").onclick = () => action(() => next && list(next));
  $("pr-draft").onclick = () => action(async () => {
    $("pr-draft").disabled = true;
    try {
      const id = workspace.projectId;
      const result = await write({action:"draft",base:create.elements.base.value});
      if (id !== workspace.projectId) return;
      create.elements.title.value = result.title;
      create.elements.body.value = result.body;
    } finally {$("pr-draft").disabled = false;}
  });
  create.onsubmit = event => {
    event.preventDefault();
    action(async () => {
      const value = Object.fromEntries(new FormData(create));
      const result = await confirmed({...value, action:"create", branch, draft:!!value.draft},
        "GitHub PR 열기", `${branch} → ${value.base} · ${value.title}`,"PR 열기");
      if (result) {
        create.reset();
        await list();
        if (result.data?.number) await open(result.data.number);
      }
    });
  };
  window.addEventListener("gpt-agent-panel-refresh", event => {
    if (event.detail.tab !== "git") return;
    if (project !== event.detail.projectId) {
      project = event.detail.projectId;
      ++generation; create.reset(); $("pr-list").replaceChildren(); detail.hidden = true;
    }
    if (view) action(() => list());
  });
  pull.disabled = true;
  pull.title = "Git 상태를 확인하는 중입니다.";
  window.addEventListener("gpt-workspace-git-state", ({detail:{reason}}) => {
    pull.disabled = !!reason;
    pull.title = reason;
    if (reason && view) { generation++; show(false); }
  });
  show(false);
})();
