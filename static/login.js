"use strict";
document.getElementById('login').onsubmit=async event=>{
  event.preventDefault();const error=document.getElementById('error');error.textContent='';
  const input=document.getElementById('password'),password=input.value;input.value='';
  try{
    const response=await fetch('/api/auth/login',{method:'POST',headers:{'Content-Type':'application/json','X-GPT-Request':'1'},body:JSON.stringify({password})});
    const result=await response.json();if(!response.ok)throw Error(result.error);location.replace('/');
  }catch(e){error.textContent=e.message||'로그인에 실패했습니다.';input.focus();}
};
