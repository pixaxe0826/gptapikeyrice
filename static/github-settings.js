"use strict";
(() => {
  const settings=document.getElementById("settings-dialog"), agent=window.GPTAgent;
  const section=document.createElement("details");section.className="admin-settings";
  section.innerHTML=`<summary>GitHub</summary>
    <form autocomplete="off"><label for="github-token">Fine-grained 개인 액세스 토큰</label>
    <div class="admin-key-row"><input id="github-token" type="password" required autocomplete="new-password" maxlength="512">
    <button type="submit">GitHub 토큰 저장</button></div></form>
    <div class="agent-actions"><button id="github-reload" type="button">연결 확인</button>
    <button id="github-delete" type="button" hidden>GitHub 토큰 삭제</button></div>
    <p id="github-status" role="status"></p><ul id="github-repos"></ul>
    <button id="github-more" type="button" hidden>다음 페이지</button>`;
  document.getElementById("integration-settings").append(section);
  const $=id=>document.getElementById(id);
  let page=1;
  function render(info){
    $("github-status").textContent=info.connected?info.login:"연결된 토큰 없음";
    $("github-delete").hidden=!info.connected;
    $("github-more").hidden=info.repos.length<30;
    const items=info.repos.map(repo=>{
      const li=document.createElement("li");
      const link=document.createElement("a");
      link.textContent=repo.full_name+(repo.private?" · 비공개":"");
      if(/^https:\/\/github\.com\//.test(repo.html_url||"")){
        link.href=repo.html_url;link.target="_blank";link.rel="noopener noreferrer";
      }
      li.append(link);return li;
    });
    $("github-repos").replaceChildren(...items);
  }
  async function attempt(operation){try{render(await operation());}catch(error){$("github-status").textContent=error.message;}}
  const load=()=>attempt(()=>agent.api("/api/github?page="+page));
  section.ontoggle=()=>{if(section.open){page=1;load();}};
  $("github-reload").onclick=()=>{page=1;load();};
  $("github-more").onclick=()=>{page++;load();};
  $("github-delete").onclick=async()=>{
    if(confirm("저장된 GitHub 토큰을 삭제할까요?"))await attempt(()=>agent.api("/api/github/delete",{}));
  };
  section.querySelector("form").onsubmit=event=>{
    event.preventDefault();
    const token=$("github-token").value;
    $("github-token").value="";
    page=1;
    attempt(()=>agent.api("/api/github",{token}));
  };
  settings.addEventListener("close",()=>{$("github-token").value="";});
})();
