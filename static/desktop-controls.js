"use strict";
(async()=>{
  try {
    const response=await fetch('/api/runtime');if(!response.ok)return;
    const runtime=await response.json(),form=document.getElementById('account-actions');
    document.getElementById('account-status').textContent = runtime.login_required ? '비밀번호로 로그인' : '로컬 접속';
    if(runtime.login_required){
      const change=document.createElement('button');change.id='change-password';change.type='button';change.textContent='비밀번호 변경';
      const dialog=document.getElementById('password-dialog'),passwordForm=document.getElementById('password-change-form'),error=document.getElementById('password-error');
      const next=document.getElementById('new-password'),repeat=document.getElementById('confirm-password');
      const minimum=runtime.min_password_length;
      next.minLength=minimum;repeat.minLength=minimum;
      document.getElementById('new-password-label').textContent=`새 비밀번호 · ${minimum}자 이상`;
      change.onclick=async()=>{
        if (!await window.GPTSettings.discard(document.getElementById('settings-dialog'))) return;
        passwordForm.reset();error.hidden=true;dialog.showModal();
      };form.append(change);
      document.getElementById('close-password').onclick=()=>dialog.close();
      dialog.addEventListener('close',()=>passwordForm.reset());
      passwordForm.onsubmit=async event=>{
        event.preventDefault();error.hidden=true;
        const current=document.getElementById('current-password');
        if(next.value!==repeat.value){error.textContent='새 비밀번호가 일치하지 않습니다.';error.hidden=false;repeat.focus();return;}
        const submit=document.getElementById('save-password');submit.disabled=true;
        try{
          const response=await fetch('/api/auth/password',{method:'POST',headers:{'X-GPT-Request':'1','Content-Type':'application/json'},body:JSON.stringify({current_password:current.value,new_password:next.value,confirmation:repeat.value})});
          const result=await response.json();
          if(!response.ok){if(result.login_required){passwordForm.reset();location.replace('/login');return;}throw Error(result.error||'비밀번호를 변경하지 못했습니다.');}
          passwordForm.reset();location.replace('/login?changed=1');
        }catch(exc){current.value='';error.textContent=exc.message;error.hidden=false;}
        finally{submit.disabled=false;}
      };
      const button=document.createElement('button');button.id='logout';button.type='button';button.textContent='로그아웃';
      button.onclick=async()=>{
        if (!await window.GPTSettings.discard(document.getElementById('settings-dialog'))) return;
        try { await window.GPTAgent.api('/api/auth/logout', {}); location.replace('/login'); }
        catch (error) { document.getElementById('account-error').textContent=error.message; }
      };form.append(button);

      const sessions = document.getElementById('account-sessions');
      const list = document.getElementById('account-session-list');
      const status = document.getElementById('account-session-status');
      const others = document.getElementById('account-revoke-others');
      const date = seconds => new Date(seconds * 1000).toLocaleString('ko-KR', {dateStyle:'medium', timeStyle:'short'});
      sessions.hidden = false;
      let generation = 0;
      async function loadSessions() {
        const ticket = ++generation;
        status.textContent = '확인 중…';
        status.dataset.error = 'false';
        try {
          const data = await window.GPTAgent.api('/api/auth/sessions');
          if (ticket !== generation) return;
          list.replaceChildren(...data.sessions.map(session => {
            const row = document.createElement('li');
            const device = document.createElement('div');
            const name = document.createElement('strong');
            name.textContent = session.device;
            device.append(name);
            if (session.current) {
              const badge = document.createElement('span');
              badge.className = 'setting-badge';
              badge.textContent = '현재 세션';
              device.append(badge);
            }
            const times = document.createElement('small');
            times.className = 'setting-help';
            times.textContent = `로그인 ${date(session.created_at)} · 마지막 접속 ${date(session.last_seen)}`;
            device.append(times);
            const revoke = window.GPTSettings.button('이 세션 로그아웃',
              () => revokeSession({id:session.id}, session.current ? '현재 세션에서 로그아웃할까요?' : `${session.device} 세션을 종료할까요?`),
              'danger');
            row.append(device, revoke);
            return row;
          }));
          others.hidden = !data.sessions.some(session => !session.current);
          status.textContent = data.sessions.length ? '' : '로그인 세션이 없습니다.';
        } catch (error) {
          if (ticket !== generation) return;
          status.textContent = error.message;
          status.dataset.error = 'true';
        }
      }
      async function revokeSession(body, message) {
        if (!await window.GPTSettings.confirm('로그인 세션 종료', message, '로그아웃')) return;
        try {
          const result = await window.GPTAgent.api('/api/auth/sessions/revoke', body);
          if (result.current) location.replace('/login');
          else await loadSessions();
        } catch (error) {
          status.textContent = error.message;
          status.dataset.error = 'true';
        }
      }
      others.onclick = () => revokeSession({others:true}, '현재 세션을 제외하고 모두 종료할까요?');
      window.addEventListener('gpt-settings-page', event => {
        if (event.detail.section === 'account') loadSessions();
      });
      if (!document.getElementById('settings-page-account').hidden) loadSessions();
    }
    if(runtime.desktop_launcher&&!runtime.login_required){
      const button=document.createElement('button');button.type='button';button.textContent='앱 종료';button.dataset.variant='danger';
      button.onclick=async()=>{
        if (!await window.GPTSettings.discard(document.getElementById('settings-dialog'))) return;
        const response=await fetch('/api/runtime/shutdown',{method:'POST',headers:{'X-GPT-Request':'1','Content-Type':'application/json'},body:'{"cancel":false}'});
        if(!response.ok){const result=await response.json();document.getElementById('account-error').textContent=result.error;return;}
        document.getElementById('settings-dialog').close();
        document.getElementById('connection').textContent='종료됨';
      };form.append(button);
    }
  }catch{}
})();
