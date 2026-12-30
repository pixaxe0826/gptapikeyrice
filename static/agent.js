/* Native run subscriptions. No credentials or provider items enter this module. */
"use strict";
(() => {
  const terminal = new Set(["completed", "failed", "cancelled", "recovery_required", "budget_exhausted"]);
  const active = new Map(), streams = new Map(), cancelWanted = new Set();
  const encoder = new TextEncoder();
  let selected = null;
  const api = async (path, body) => {
    const response = await fetch(path, body === undefined ? {} : {method:"POST", headers:{"Content-Type":"application/json","X-GPT-Request":"1"}, body:JSON.stringify(body)});
    const value = await response.json();
    if(!response.ok&&value.login_required){location.replace('/login');throw new Error('다시 로그인하세요.');}
    if (!response.ok) {
      const error = new Error(value.error || `HTTP ${response.status}`);
      error.status = response.status;
      throw error;
    }
    return value;
  };
  const delay = ms => new Promise(resolve => setTimeout(resolve, ms));
  function emit(run, event) {
    window.dispatchEvent(new CustomEvent("gpt-agent-event", {detail:{run, event}}));
  }
  function watch(run, listener) {
    let stream = streams.get(run.id);
    if (!stream) {
      stream = {run, listeners:new Set(), seq:0, done:false, result:null};
      streams.set(run.id, stream);
      stream.promise = pump(stream);
    }
    if (listener) stream.listeners.add(listener);
    return stream;
  }
  async function pump(stream) {
    let attempts = 0;
    while (!stream.done) {
      try {
        const response = await fetch(`/api/runs/${stream.run.id}/events?after=${stream.seq}`);
        if (!response.ok) throw new Error(`연결 오류 (HTTP ${response.status})`);
        const reader = response.body.getReader(), decoder = new TextDecoder();
        let buffer = "";
        try {
          while (true) {
            const {done, value} = await reader.read();
            if (done) break;
            buffer += decoder.decode(value, {stream:true}).replace(/\r\n/g,"\n");
            let end;
            while ((end = buffer.indexOf("\n\n")) >= 0) {
              const block = buffer.slice(0,end); buffer = buffer.slice(end+2);
              const data = block.split("\n").filter(line=>line.startsWith("data:")).map(line=>line.slice(5).trimStart()).join("\n");
              if (!data) continue;
              const event = JSON.parse(data);
              if (event.seq <= stream.seq) continue;
              stream.seq = event.seq; attempts = 0;
              emit(stream.run, event);
              for (const callback of stream.listeners) callback(event);
            }
          }
        } finally { reader.releaseLock(); }
        const {run} = await api(`/api/runs/${stream.run.id}`);
        if (terminal.has(run.status)) {
          stream.done = true; stream.result = run;
          emit(run, {type:"settled", data:run});
          return run;
        }
        await delay(250);
      } catch (error) {
        if (++attempts > 20) {
          emit(stream.run,{type:"connection.error",data:{note:error.message}});
          throw error;
        }
        await delay(Math.min(1000*attempts,5000));
      }
    }
    return stream.result;
  }
  const native = window.GPTAgent = {
    enabled:false, currentChat:null, api,
    ready: null,
    async selectChat(chatId) {
      this.currentChat = chatId;
      if (selected === chatId) return;
      selected = chatId;
      window.dispatchEvent(new CustomEvent("gpt-agent-chat",{detail:{chatId}}));
      if (!chatId || !await this.ready) return;
      try {
        const {run} = await api("/api/runs?chat_id="+encodeURIComponent(chatId));
        if (run && !terminal.has(run.status)) {
          active.set(chatId,run.id);
          watch(run).promise.catch(()=>{});
        }
      } catch { /* Legacy chat remains usable while server starts. */ }
    },
    async cancelChat(chatId) {
      cancelWanted.add(chatId);
      let runId = active.get(chatId);
      if (!runId) {
        const data = await api("/api/runs?chat_id="+encodeURIComponent(chatId));
        runId = data.run?.id;
      }
      if (runId) await api(`/api/runs/${runId}/cancel`, {});
    },
    async resumeChat(chatId) {
      const {run:previous}=await api('/api/runs?chat_id='+encodeURIComponent(chatId));
      if(!previous)throw Error('이어갈 실행 기록이 없습니다.');
      const {chat}=await api('/api/chats/get?id='+encodeURIComponent(chatId));
      const {run}=await api(`/api/runs/${previous.id}/resume`,{revision:chat.revision,request_id:crypto.randomUUID()});
      active.set(chatId,run.id);watch(run).promise.catch(()=>{});
      window.dispatchEvent(new CustomEvent('gpt-agent-run-started',{detail:{run}}));
      window.dispatchEvent(new CustomEvent('gpt-open-source',{detail:{chat_id:chatId}}));
      return run;
    },
    async submit(payload, job) {
      cancelWanted.delete(payload.chat_id);
      if (this.projectForChat) payload.project_id = this.projectForChat(payload.chat_id);
      const {run} = await api("/api/runs", {...payload,request_id:payload.answer_id});
      active.set(payload.chat_id,run.id); job.runId = run.id;
      window.dispatchEvent(new CustomEvent("gpt-agent-run-started",{detail:{run}}));
      if (cancelWanted.has(payload.chat_id) || job.controller.signal.aborted) {
        await api(`/api/runs/${run.id}/cancel`,{});
        throw new DOMException("Aborted","AbortError");
      }
      const body = new ReadableStream({
        start(controller) {
          let closed = false;
          const send = value => { if (!closed) controller.enqueue(encoder.encode(JSON.stringify(value)+"\n")); };
          const callback = event => {
            if (run.persistent) return;
            if (event.type === "text.delta") send({type:"delta",content:event.data.text});
            else if (event.type === "round.start") send({type:"reset"});
          };
          const stream = watch(run,callback);
          const abort = () => { if (!closed) { closed=true; stream.listeners.delete(callback); controller.error(new DOMException("Aborted","AbortError")); } };
          job.controller.signal.addEventListener("abort",abort,{once:true});
          send({type:"model",model:run.model,provider:run.provider,reasoning_effort:run.reasoning_effort});
          stream.promise.then(final => {
            stream.listeners.delete(callback);
            job.controller.signal.removeEventListener("abort",abort);
            if (closed) return;
            if (final.status === "completed") {
              send({type:"replace",content:final.content});
              send({type:"done",usage:final.usage,model:final.model,finish_reason:"stop"});
            } else if(final.status==="budget_exhausted") {
              send({type:"replace",content:final.content});
              send({type:"done",usage:final.usage,model:final.model,finish_reason:"paused",note:final.note});
            } else send({type:"error",error:final.note || "작업이 중단됐습니다."});
            closed=true; controller.close();
          }).catch(error => { if (!closed) {closed=true;controller.error(error);} });
        },
      });
      return new Response(body,{headers:{"Content-Type":"application/x-ndjson"}});
    },
  };
  native.ready = api("/api/runtime").then(value => {
    native.runtime=value; native.enabled=!!value.agent_version;
    window.dispatchEvent(new CustomEvent("gpt-agent-ready",{detail:value}));
    return native.enabled;
  }).catch(()=>false);
})();
