"use strict";
(() => {
  const settings=document.getElementById("settings-dialog"), agent=window.GPTAgent;
  const section=document.createElement("details");section.className="admin-settings";
  section.innerHTML=`<summary>Anthropic API 키</summary>
    <form autocomplete="off"><label for="anthropic-key">Claude API 키</label>
    <div class="admin-key-row"><input id="anthropic-key" type="password" required autocomplete="new-password" maxlength="512">
    <button type="submit">Claude 키 저장</button></div></form>
    <button id="anthropic-delete" type="button" class="text-button" hidden>Claude 키 삭제</button>
    <p id="anthropic-status" role="status"></p>`;
  document.getElementById("provider-keys").insertBefore(section, document.getElementById("admin-settings"));
  const input=document.getElementById("anthropic-key"), status=document.getElementById("anthropic-status");
  const remove=document.getElementById("anthropic-delete");
  async function update(operation,changed=false){
    try {
      const {configured}=await operation();
      status.textContent=configured?"저장됨 · 모델 목록에서 Claude를 선택하세요.":"연결된 키 없음";
      remove.hidden=!configured;
      if(changed)window.dispatchEvent(new CustomEvent("gpt-anthropic-key",{detail:{configured}}));
    } catch(error){status.textContent=error.message;}
  }
  section.ontoggle=()=>{if(section.open)update(()=>agent.api("/api/providers/anthropic"));};
  section.querySelector("form").onsubmit=event=>{
    event.preventDefault();
    const key=input.value;input.value="";
    update(()=>agent.api("/api/providers/anthropic",{key}),true);
  };
  remove.onclick=()=>{
    if(confirm("저장된 Anthropic 키를 삭제할까요?"))update(()=>agent.api("/api/providers/anthropic/delete",{}),true);
  };
  settings.addEventListener("close",()=>{input.value="";});
})();
