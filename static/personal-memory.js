"use strict";
(() => {
  const api=window.GPTAgent.api,w=window.GPTWorkspace,$=id=>document.getElementById(id);
  const dialog=document.createElement('dialog');dialog.id='personal-memory';dialog.className='personal-memory';
  dialog.setAttribute('aria-labelledby','personal-title');
  dialog.innerHTML='<div class="dialog-heading"><h2 id="personal-title">기억</h2><div class="dialog-tools"><button id="personal-archive">대화·연결</button><button id="personal-close" class="icon-button" aria-label="기억 닫기">×</button></div></div>'+
    '<div class="personal-toolbar"><input id="personal-query" type="search" placeholder="기억 검색" aria-label="기억 검색"><select id="personal-scope" aria-label="기억 범위"><option value="all">전체 기억</option><option value="project">현재 프로젝트</option></select><button id="personal-new">＋ 추가</button></div>'+
    '<div class="personal-auto"><label><input id="personal-auto" type="checkbox"> 자동 정리</label><span id="personal-status" role="status"></span><button id="personal-organize">기존 대화 정리</button><button id="personal-cancel" hidden>정리 중지</button></div>'+
    '<p id="personal-error" class="settings-error" role="alert" hidden></p><div class="personal-layout"><div id="personal-groups"></div><aside id="personal-detail" hidden aria-label="기억 내용"></aside></div>'+
    '<footer id="personal-usage"></footer>';
  document.body.append(dialog);
  const sections={self:'나',topics:'주제',domains:'영역'};
  const types={preference:'응답·작업 선호',profile:'프로필',device:'기기',decision:'결정',goal:'목표',interest:'관심사'};
  let groups=[],organization={},selected=null,timer=null,ticket=0,editing=false;
  function element(tag,text,cls){const e=document.createElement(tag);if(text!==undefined)e.textContent=text;if(cls)e.className=cls;return e;}
  function button(text,action){const b=element('button',text);b.type='button';b.onclick=()=>act(action);return b;}
  async function act(action){$('personal-error').hidden=true;try{await action();}catch(e){$('personal-error').textContent=e.message;$('personal-error').hidden=false;}}
  function date(text){
    const seconds=(Date.now()-Date.parse(text))/1000;
    if(seconds<60)return '방금 업데이트';
    if(seconds<3600)return Math.floor(seconds/60)+'분 전 업데이트';
    if(seconds<86400)return Math.floor(seconds/3600)+'시간 전 업데이트';
    return new Date(text).toLocaleDateString('ko-KR',{month:'long',day:'numeric'})+' 업데이트';
  }
  function render(){
    const root=$('personal-groups'),query=$('personal-query').value.toLocaleLowerCase();root.replaceChildren();
    let count=0;
    for(const [key,label] of Object.entries(sections)){
      const visible=groups.filter(g=>g.section===key&&(g.title+' '+g.memories.map(r=>r.content).join(' ')).toLocaleLowerCase().includes(query));
      const section=element('section',undefined,'personal-section');section.append(element('h3',label));
      for(const group of visible){
        count++;
        const row=element('button',undefined,'personal-row');row.type='button';row.dataset.topic=group.key;row.dataset.section=key;
        row.setAttribute('aria-expanded',String(selected===key+'/'+group.key));
        const name=element('strong',group.title);if(group.review_count)name.append(element('small','검토 '+group.review_count,'personal-review'));
        row.append(name,element('span',group.summary,'personal-summary'),element('time',date(group.updated_at)));
        row.querySelector('time').dateTime=group.updated_at;
        row.onclick=()=>{selected=key+'/'+group.key;editing=false;render();renderDetail();};
        section.append(row);
      }
      if(!visible.length)section.append(element('p',query?'검색 결과 없음':'아직 저장된 기억이 없습니다.','personal-empty'));
      root.append(section);
    }
    root.dataset.count=count;
  }
  function renderDetail(){
    if(editing)return;
    const root=$('personal-detail'),group=groups.find(g=>selected===g.section+'/'+g.key);root.replaceChildren();root.hidden=!group;
    if(!group)return;
    const heading=element('div',undefined,'personal-detail-heading');heading.append(element('h3',group.title),button('×',()=>{selected=null;render();renderDetail();}));root.append(heading);
    const all=groups.flatMap(g=>g.memories);
    for(const memory of group.memories){
      const card=element('article',undefined,'personal-fact');card.dataset.memoryId=memory.id;
      card.append(element('small',(memory.scope==='global'?'전체 프로젝트':'프로젝트')+' · '+(types[memory.fact_type]||'기억')+' · '+(memory.status==='active'?'저장됨':memory.status==='candidate'?'검토 필요':'원문 변경·공유 해제')));
      card.append(element('p',memory.content));
      if(memory.compression){const c=memory.compression;card.append(element('small','원문 인용 압축 · '+c.source_chars.toLocaleString()+' → '+c.content_chars.toLocaleString()+'자'));}
      const controls=element('div',undefined,'personal-controls');
      controls.append(button('수정',()=>edit(memory,group)),button('잊기',async()=>{
        await api('/api/memories/forget',{memory_id:memory.id,expected_version:memory.version});await refresh();
      }));
      if(memory.status==='candidate'){
        const target=all.find(r=>r.id===memory.conflict_with);
        if(target){const previous=element('blockquote','기존 기억: '+target.content);card.append(previous);}
        controls.prepend(button(target?'기존 기억 교체':'기억에 반영',async()=>{
          await api('/api/memory/accept',{memory_id:memory.id,expected_version:memory.version,target_version:target?.version??null});await refresh();
        }));
      }
      if(memory.source_chat_id){
        const quote=element('blockquote',memory.evidence);quote.className='personal-quote';card.append(quote);
        controls.append(button('원문 보기',()=>{
          dialog.close();window.dispatchEvent(new CustomEvent('gpt-open-source',{detail:{chat_id:memory.source_chat_id,message_id:memory.source_message_id}}));
        }));
      }else card.append(element('small','직접 편집한 기억'));
      card.append(controls,element('time',date(memory.updated_at)));root.append(card);
    }
  }
  function edit(memory=null,group=null){
    editing=true;const root=$('personal-detail');root.hidden=false;root.replaceChildren();
    const heading=element('div',undefined,'personal-detail-heading');heading.append(element('h3',memory?'기억 수정':'기억 추가'),button('취소',()=>{editing=false;renderDetail();}));root.append(heading);
    const form=element('form',undefined,'personal-form');
    function field(label,id,tag='input',options=null){
      const wrapper=element('label',label),input=element(tag);input.id=id;
      if(options)for(const [value,text] of Object.entries(options)){const option=element('option',text);option.value=value;input.append(option);}
      wrapper.append(input);form.append(wrapper);return input;
    }
    const section=field('분류','personal-edit-section','select',sections);section.value=group?.section||'self';
    const title=field('묶음 이름','personal-edit-title');title.required=true;title.maxLength=80;title.value=group?.title||'선호';
    const type=field('유형','personal-edit-type','select',types);type.value=memory?.fact_type||'preference';
    const scope=field('범위','personal-edit-scope','select',{global:'전체 프로젝트',project:'현재 프로젝트'});scope.value=memory?.scope||'global';scope.disabled=!!memory;
    const key=field('항목 이름','personal-edit-key');key.required=true;key.maxLength=160;key.value=memory?.key||'';key.readOnly=!!memory;
    const content=field('기억할 내용','personal-edit-content','textarea');content.rows=6;content.maxLength=4000;content.required=true;content.value=memory?.content||'';
    const submit=element('button','저장');submit.type='submit';form.append(submit);
    form.onsubmit=e=>{e.preventDefault();act(async()=>{
      if(scope.value==='project'&&!memory?.project_id&&!w.projectId)throw new Error('먼저 프로젝트를 선택하세요.');
      const known=groups.find(g=>g.section===section.value&&g.title.toLocaleLowerCase()===title.value.trim().toLocaleLowerCase());
      const topicKey=known?.key||title.value.trim().toLocaleLowerCase();
      await api('/api/memories',{scope:scope.value,project_id:memory?.project_id||w.projectId,key:key.value,content:content.value,expected_version:memory?.version??null,
        facet:{section:section.value,topic_key:topicKey,topic_title:title.value,fact_type:type.value,importance:memory?.importance||2}});
      selected=section.value+'/'+topicKey;editing=false;await refresh();
    });};
    root.append(form);content.focus();
  }
  async function refresh(){
    const thisTicket=++ticket,project=$('personal-scope').value==='project'?w.projectId:null;
    const result=await api('/api/memory/organized'+(project?'?project_id='+encodeURIComponent(project):''));
    if(thisTicket!==ticket||!dialog.open)return;
    const changed=JSON.stringify(groups)!==JSON.stringify(result.groups);
    groups=result.groups;organization=result.organization;
    $('personal-auto').checked=organization.enabled;
    $('personal-organize').disabled=!organization.enabled||organization.active>0;
    $('personal-cancel').hidden=!organization.active;
    const recent=[...organization.jobs].sort((a,b)=>Date.parse(b.updated_at)-Date.parse(a.updated_at));
    const job=recent.find(j=>j.status==='running'||j.status==='applying')||recent[0],states={queued:'정리 대기',running:'정리 중',applying:'저장 중',completed:'정리 완료',failed:'정리 실패',interrupted:'다시 정리 필요',cancelled:'정리 중지'};
    $('personal-status').textContent=job?(states[job.status]||job.status)+' · '+job.model+' · '+(organization.scans.completed||0)+'개 입력 확인 · '+groups.reduce((n,g)=>n+g.memories.length,0)+'개 기억':'';
    if(job&&['failed','interrupted'].includes(job.status)){$('personal-error').textContent=job.note;$('personal-error').hidden=false;}
    const usage=organization.usage;
    $('personal-usage').textContent='자동 정리 '+organization.requests+'회 · '+usage.total_tokens.toLocaleString()+' 토큰'+(organization.unknown_requests?' · 사용량 미확인 '+organization.unknown_requests+'회':'')+' · 선택 모델의 API 사용량에 포함';
    if(changed||!$('personal-groups').children.length){render();renderDetail();}
  }
  async function open(){if(!dialog.open)dialog.showModal();$('personal-scope').options[1].disabled=!w.projectId;if(!w.projectId)$('personal-scope').value='all';await act(refresh);render();renderDetail();clearInterval(timer);timer=setInterval(()=>act(refresh),2500);}
  $('personal-close').onclick=()=>dialog.close();dialog.addEventListener('close',()=>{clearInterval(timer);timer=null;ticket++;editing=false;});
  $('personal-query').oninput=render;$('personal-scope').onchange=()=>act(refresh);
  $('personal-new').onclick=()=>edit();
  $('personal-auto').onchange=()=>act(async()=>{await api('/api/memory/auto',{enabled:$('personal-auto').checked});await refresh();});
  $('personal-organize').onclick=()=>act(async()=>{await api('/api/memory/organize',{});await refresh();});
  $('personal-cancel').onclick=()=>act(async()=>{await api('/api/memory/cancel',{});await refresh();});
  $('personal-archive').onclick=()=>{dialog.close();window.dispatchEvent(new CustomEvent('gpt-open-vault'));};
  window.PersonalMemory={open};
  window.addEventListener('gpt-open-personal-memory',open);
})();
