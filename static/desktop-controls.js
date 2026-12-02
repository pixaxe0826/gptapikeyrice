"use strict";
(async()=>{
  try {
    const response=await fetch('/api/runtime');if(!response.ok)return;
    const runtime=await response.json(),form=document.getElementById('key-form');
    if(runtime.login_required){
      const button=document.createElement('button');button.type='button';button.textContent='로그아웃';
      button.onclick=async()=>{await fetch('/api/auth/logout',{method:'POST',headers:{'X-GPT-Request':'1','Content-Type':'application/json'},body:'{}'});location.replace('/login');};form.append(button);
    }
    if(runtime.desktop_launcher&&!runtime.login_required){
      const button=document.createElement('button');button.type='button';button.textContent='앱 종료';
      button.onclick=async()=>{
        const response=await fetch('/api/runtime/shutdown',{method:'POST',headers:{'X-GPT-Request':'1','Content-Type':'application/json'},body:'{"cancel":false}'});
        if(!response.ok){const result=await response.json();alert(result.error);return;}
        document.getElementById('settings-dialog').close();document.getElementById('connection').textContent='종료됨';
      };form.append(button);
    }
  }catch{}
})();
