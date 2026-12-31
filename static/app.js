/* API credentials are never persisted in browser storage. */
"use strict";
(() => {
  const $ = (id) => document.getElementById(id);
  const MODEL = "gpt-6.1-sol";
  const settingsUI = window.GPTSettings;
  let defaultModel = MODEL, outputLimit = 16384, reasoningByModel = {};
  const HISTORY_KEY = "gpt-local.history.v1";
  const PREFS_KEY = "gpt-local.preferences.v1";
  const RECOVERY_KEY = "gpt-local.recovery.v2";
  let chats = [], activeId = null, configured = false, claudeConfigured = false, localConfigured = false, vaultReady = false, toastTimer;
  let startupReady = false;
  const runs = new Map(), preparations = new Set(), drafts = new Map(), chatErrors = new Map(), unread = new Set();
  let remoteActive = new Set(), polling = false;
  const effortLabels = {default:"모델 기본", none:"없음", minimal:"최소", low:"낮음", medium:"보통", high:"높음", xhigh:"매우 높음", max:"최대"};
  const effortProfiles = new Map();
  let settingsEfforts = new Map(), effortTicket = 0, effortReady = false, settingsChatId = null;
  let modelData = null, modelError = "", modelTicket = 0, usageBusy = false;
  const FONT_MIN = 12, FONT_MAX = 22, FONT_DEFAULT = 15;
  const FONT_PRESETS = [[13, "작게"], [15, "보통"], [17, "크게"], [19, "아주 크게"], [21, "최대"]];
  let prefs = { theme: "dark", fontSize: FONT_DEFAULT, stream: true, activeId: null, useKnowledge: true, vaultMigrated: false, recentModels: [] };

  function toast(text) {
    $("toast").textContent = text;
    $("toast").hidden = false;
    clearTimeout(toastTimer);
    toastTimer = setTimeout(() => { $("toast").hidden = true; }, 3000);
  }
  function showError(text) {
    $("error-text").textContent = text;
    $("error-banner").hidden = false;
  }
  function storageState(state) {
    const labels = {loading:"불러오는 중", saving:"저장 중", saved:"저장됨", error:"저장 실패"};
    const element = $("storage-status");
    element.dataset.state = state;
    element.textContent = state === "saved" ? "✓" : state === "error" ? "!" : "…";
    element.title = labels[state];
    element.setAttribute("aria-label", labels[state]);
  }
  function storePrefs() {
    prefs.activeId = activeId;
    try { localStorage.setItem(PREFS_KEY, JSON.stringify(prefs)); }
    catch { toast("브라우저 저장소를 사용할 수 없습니다. 설정이 유지되지 않을 수 있어요."); }
  }
  function persist() {
    storePrefs();
  }
  async function readJSON(path) {
    const response = await fetch(path);
    const data = await response.json();
    if(!response.ok&&data.login_required){location.replace('/login');throw new Error('다시 로그인하세요.');}
    if (!response.ok) throw new Error(data.error || "로컬 저장소를 읽지 못했습니다.");
    return data;
  }
  async function saveChat(chat) {
    if (activeId === chat.id) storageState("saving");
    try {
      const {historyMessages,historyOffset,historyEnd,...payload}=chat;
      const data = await api("/api/chats/save", {chat:payload});
      chat.revision = data.chat.revision; chat.updated_at = data.chat.updated_at;
      if((chat.message_offset||0)!==(data.chat.message_offset||0)){
        chat.messages=data.chat.messages.map(m=>{const old=chat.messages.find(n=>n.id===m.id);return old?Object.assign(old,m):m;});delete chat.historyMessages;delete chat.historyOffset;delete chat.historyEnd;
      }
      chat.history=data.chat.history;chat.message_offset=data.chat.message_offset||0;
      for(const key of ['title','pinned','archived','preference_version'])chat[key]=data.chat[key];
      await window.GPTProjects?.ensureMembership(chat.id);
      chat.unsaved = false;
      if (data.warning) chatError(chat, data.warning);
      try {
        const backup = JSON.parse(localStorage.getItem(RECOVERY_KEY) || "null");
        if (backup?.id === chat.id) localStorage.removeItem(RECOVERY_KEY);
      } catch { /* A previous recovery copy remains untouched if it cannot be read. */ }
      if (activeId === chat.id) storageState("saved");
      return data.chat;
    } catch (error) {
      chat.unsaved = true;
      try { localStorage.setItem(RECOVERY_KEY, JSON.stringify(chat)); } catch { /* Reported below. */ }
      if (activeId === chat.id) storageState("error");
      throw error;
    }
  }
  async function loadVault() {
    try {
      let data = await readJSON("/api/chats");
      if (!prefs.vaultMigrated) {
        for (const legacy of chats) {
          if (!data.chats.some(chat => chat.id === legacy.id)) {
            await saveChat({...legacy, revision:0, shared:true, concepts:[]});
          }
        }
        data = await readJSON("/api/chats");
        prefs.vaultMigrated = true;
      }
      remoteActive = new Set(data.active_chats || []);
      for(const pref of data.preferences||[]){const chat=chats.find(c=>c.id===pref.id);if(chat)Object.assign(chat,pref);}
      const local = chats.filter(chat => runs.has(chat.id) || preparations.has(chat.id) || chat.unsaved);
      chats = data.chats.map(chat => local.find(item => item.id === chat.id) || chat);
      for (const chat of local) if (!chats.some(item => item.id === chat.id)) chats.unshift(chat);
      activeId = chats.some(chat => chat.id === activeId) ? activeId : null;
      vaultReady = true; persist(); renderConversation();
      storageState("saved");
    } catch (error) {
      showError(error.message + " 원본 기록은 보존됩니다. 저장소를 확인한 뒤 새로고침하세요.");
      storageState("error");
    }
  }
  async function syncChat(chat) {
    if (!chat.revision || chat.unsaved) return;
    const data = await readJSON("/api/chats/get?id=" + encodeURIComponent(chat.id));
    if (data.generating) throw new Error("서버가 이전 응답을 정리 중입니다. 잠시 후 다시 보내세요.");
    Object.assign(chat, data.chat);
    for (const message of chat.messages) {
      if (message.status === "pending") message.status = "interrupted";
    }
  }
  function loadState() {
    try {
      const saved = JSON.parse(localStorage.getItem(PREFS_KEY) || "null");
      if (saved && typeof saved === "object") {
        prefs.theme = saved.theme === "light" ? "light" : "dark";
        prefs.fontSize = clampFontSize(saved.fontSize);
        prefs.stream = saved.stream !== false;
        prefs.activeId = typeof saved.activeId === "string" ? saved.activeId : null;
        prefs.useKnowledge = saved.useKnowledge !== false;
        prefs.vaultMigrated = saved.vaultMigrated === true;
        prefs.recentModels = Array.isArray(saved.recentModels) ? saved.recentModels.filter(model => typeof model === "string").slice(0, 5) : [];
      }
      const history = JSON.parse(localStorage.getItem(HISTORY_KEY) || "[]");
      if (Array.isArray(history)) {
        chats = history.filter(c => c && typeof c.id === "string" && Array.isArray(c.messages)).map(c => ({
          id: c.id,
          title: typeof c.title === "string" ? c.title : "새 대화",
          messages: c.messages.filter(m => m && ["user", "assistant"].includes(m.role) &&
            typeof m.content === "string").map(m => ({
              id: typeof m.id === "string" ? m.id : crypto.randomUUID(),
              role: m.role, content: m.content,
              status: m.role === "user" ? "complete" :
                (m.status === "complete" ? "complete" : "interrupted"),
              note: typeof m.note === "string" ? m.note : "",
            })),
        }));
      }
      activeId = prefs.activeId;
    } catch { showError("저장된 대화 기록을 읽지 못했습니다. 새 대화는 사용할 수 있습니다."); }
    applyTheme();
    $("streaming").checked = prefs.stream;
    $("use-knowledge").checked = prefs.useKnowledge;
  }
  function clampFontSize(value) {
    const n = Number(value);
    return Number.isFinite(n) ? Math.min(FONT_MAX, Math.max(FONT_MIN, Math.round(n))) : FONT_DEFAULT;
  }
  function fontSizeName(size) {
    return FONT_PRESETS.find(([v]) => v === size)?.[1] || "";
  }
  function initFontSizeControls() {
    for (let size = FONT_MIN; size <= FONT_MAX; size++) {
      const name = fontSizeName(size);
      $("settings-font").add(new Option(size + "픽셀" + (name ? " · " + name : ""), size));
    }
  }
  function applyTheme() {
    document.documentElement.dataset.theme = prefs.theme;
    document.documentElement.dataset.fontSize = String(prefs.fontSize);
    document.documentElement.style.setProperty("--font-size", prefs.fontSize + "px");
    $("settings-theme").value = prefs.theme;
    $("settings-font").value = prefs.fontSize;
  }
  const current = () => chats.find(c => c.id === activeId);
  const isBusy = (chat = current()) => !!chat && (runs.has(chat.id) || preparations.has(chat.id) || remoteActive.has(chat.id));
  const anyBusy = () => runs.size > 0 || preparations.size > 0 || remoteActive.size > 0;
  const providerFor=model=>{const m=String(model||"").toLowerCase();return m.startsWith("local/")?"local":m.startsWith("claude-")?"anthropic":"openai";};
  const providerLabel=model=>({anthropic:"Anthropic",local:"Local AI"}[providerFor(model)]||"OpenAI");
  const readyFor=model=>providerFor(model)==="local"?localConfigured:providerFor(model)==="anthropic"?claudeConfigured:configured;
  const currentEffort = () => current()?.reasoning_effort || reasoningByModel[defaultModel] || "default";
  function rememberDraft() { drafts.set(activeId || "new", $("prompt").value); }
  function chatError(chat, text) {
    chatErrors.set(chat.id, text);
    if (chat.id === activeId) showError(text);
  }
  window.addEventListener('gpt-open-source',event=>openSource(event.detail));
  function selectChat(id) {
    window.GPTProjects?.selectForChat(id);
    rememberDraft(); activeId = id; unread.delete(id);
    persist(); renderConversation(); closeSidebar();
  }
  async function pollRemote() {
    const targets = [...remoteActive].filter(id => !runs.has(id) && !preparations.has(id));
    if (polling || !targets.length) return;
    polling = true;
    try {
      const results = await Promise.allSettled(targets.map(async id => {
        const data = await readJSON("/api/chats/get?id=" + encodeURIComponent(id));
        if (runs.has(id) || preparations.has(id)) return;
        if (!data.generating) {
          remoteActive.delete(id);
          const chat = chats.find(item => item.id === id);
          if (chat && !chat.unsaved) Object.assign(chat, data.chat);
          if (id === activeId) { rememberDraft(); renderConversation(); }
          else unread.add(id);
        }
      }));
      if (results.some(result => result.status === "rejected")) $("storage-status").title = "다른 창의 생성 상태를 확인하지 못했습니다.";
      renderSidebar(); updateControls();
    } finally { polling = false; }
  }
  function syncSidebar() {
    const mobile = window.matchMedia("(max-width:800px)").matches;
    const open = $("sidebar").classList.contains("open");
    $("sidebar").inert = mobile && !open;
    $("sidebar-overlay").hidden = !mobile || !open;
    $("menu").setAttribute("aria-expanded", String(mobile && open));
  }
  function closeSidebar() {
    $("sidebar").classList.remove("open");
    syncSidebar();
  }
  function renderSidebar() {
    const busyIds=chats.filter(chat=>isBusy(chat)).map(chat=>chat.id);
    const normalChats=chats.filter(chat=>!chat.archived).sort((a,b)=>Number(!!b.pinned)-Number(!!a.pinned)||Date.parse(b.updated_at)-Date.parse(a.updated_at));
    const rawQuery=($("chat-search")?.value||"").trim();
    const query=rawQuery.toLowerCase();
    if($("chat-search-clear"))$("chat-search-clear").hidden=!rawQuery;
    window.GPTProjects?.update(normalChats,activeId,busyIds,{query,unread,chatErrors,onSelect:selectChat});
    window.GPTChatActions?.update(chats,activeId,busyIds);
    const scopedChats=window.GPTProjects?.visibleChats(normalChats)||normalChats;
    const visibleChats=query
      ? scopedChats.filter(chat=>
          (chat.title||"").toLowerCase().includes(query)
          || (chat.messages||[]).some(m=>(m.content||"").toLowerCase().includes(query)
              || (m.annotations||[]).some(a=>(a.quote||"").toLowerCase().includes(query)||(a.comment||"").toLowerCase().includes(query))))
      : scopedChats;
    $("chat-count").textContent = query ? `${visibleChats.length}/${scopedChats.length}` : String(visibleChats.length);
    $("chat-list").replaceChildren();
    if (query && !visibleChats.length) {
      const empty = document.createElement("p");
      empty.className = "empty-history";
      empty.textContent = "일치하는 대화가 없습니다.";
      $("chat-list").append(empty);
      return;
    }
    for (const chat of visibleChats) {
      const row = document.createElement("div");
      row.className = "chat-row" + (chat.id === activeId ? " active" : "");
      row.dataset.chatId=chat.id;
      const button = document.createElement("button");
      button.type = "button";
      button.textContent = chat.title;
      button.setAttribute('aria-label',chat.title);
      if(chat.pinned){const pin=document.createElement('span');pin.className='chat-pin';pin.textContent='⌖';pin.setAttribute('aria-hidden','true');button.prepend(pin);}
      button.title = chat.title;
      if (chat.id === activeId) button.setAttribute("aria-current", "page");
      button.addEventListener("click", () => {
        selectChat(chat.id);
      });
      row.append(button);
      if (isBusy(chat) || unread.has(chat.id) || chatErrors.has(chat.id)) {
        const state = document.createElement("span");
        state.className = "chat-indicator " + (isBusy(chat) ? "generating" : chatErrors.has(chat.id) ? "failed" : "complete");
        state.title = isBusy(chat) ? "생성 중" : chatErrors.has(chat.id) ? "오류" : "새 응답";
        state.setAttribute("role", "status"); state.setAttribute("aria-label", state.title);
        row.append(state);
      }
      const more=document.createElement('button');more.type='button';more.className='chat-more';more.textContent='⋯';more.title='채팅 관리';more.setAttribute('aria-label',chat.title+' 더 보기');more.setAttribute('aria-haspopup','menu');
      more.onclick=()=>window.GPTChatActions?.openFor(chat.id,more);row.append(more);
      $("chat-list").append(row);
    }
  }
  async function deleteChat(chatId){
    try{
      const data=await readJSON('/api/chats/get?id='+encodeURIComponent(chatId));
      if(data.generating)throw new Error('작업 중인 대화는 완료 후 삭제하세요.');
      if(!await confirmAction('대화 삭제','“'+data.chat.title+'”을 삭제할까요? Markdown 원본은 로컬 휴지통에 보관됩니다.'))return;
      await api('/api/chats/archive',{chats:[{id:chatId,revision:data.chat.revision}]});
      chats=chats.filter(c=>c.id!==chatId);drafts.delete(chatId);unread.delete(chatId);chatErrors.delete(chatId);
      window.GPTAnnotations?.clearDraft(chatId);
      if(activeId===chatId)activeId=null;
      persist();renderConversation();window.dispatchEvent(new CustomEvent('gpt-chat-deleted',{detail:{chat_id:chatId}}));
    }catch(error){showError(error.message);}
  }
  function newChat() {
    rememberDraft(); drafts.set("new", "");
    activeId = null;
    $("prompt").value = "";
    $("error-banner").hidden = true;
    storePrefs(); renderConversation(); resizeInput(); closeSidebar(); $("prompt").focus();
  }
  async function api(path, body) {
    const response = await fetch(path, {
      method: "POST",
      headers: { "Content-Type": "application/json", "X-GPT-Request": "1" },
      body: JSON.stringify(body),
    });
    const data = await response.json();
    if(!response.ok&&data.login_required){location.replace('/login');throw new Error('다시 로그인하세요.');}
    if (!response.ok) throw new Error(data.error || "요청을 처리하지 못했습니다.");
    return data;
  }
  function setKeyState(value) {
    configured = value;
    const conn = $("connection");
    if (conn) {
      conn.classList.toggle("ready", value);
      conn.replaceChildren();
      conn.append(document.createElement("i"));
      if (!value) conn.append(document.createTextNode("키 연결"));
      conn.title = value ? "API 키 저장됨" : "API 키 설정";
    }
    $("key-dot").classList.toggle("ready", value);
    settingsUI.checked($("openai-key-status"), $("saved-label"), value);
    $("delete-key").hidden = !value;
    $("api-key").placeholder = value ? "새 키" : "sk-…";
    updateControls();
  }
  async function status() {
    try {
      const data = await readJSON("/api/status");
      if (data.app !== "openai-local-chat-v1") throw new Error("OpenAI 로컬 앱 서버가 아닙니다. 실행창의 주소를 확인하세요.");
      defaultModel = data.model; outputLimit = data.max_output_tokens;
      reasoningByModel = data.reasoning_by_model || {};
      if ($("show-thinking")) $("show-thinking").checked = data.show_thinking === true;
      updateModelLabels();
      claudeConfigured=data.anthropic_configured===true;
      localConfigured=data.local_configured===true;
      setKeyState(data.configured);
      setAdminState(!!data.admin_configured);
      if (data.storage) {
        const backends = {"AES-GCM encrypted files":"AES-GCM 암호화 파일","macOS Keychain":"macOS 키체인","Windows DPAPI":"Windows 데이터 보호","Unavailable":"사용할 수 없음"};
        $("key-storage-fact").textContent = backends[data.storage.key_backend] || data.storage.key_backend;
        $("data-storage-fact").textContent = data.storage.data_directory;
        $("data-format-fact").textContent = data.storage.chat_format;
      }
      if (data.vault_error) showError(data.vault_error);
      if (data.local_ai) window.GPTLocalLoader?.setConfigHint?.(data.local_ai);
      if (configured || claudeConfigured || localConfigured) await loadModels();
      return true;
    } catch (err) { showError(err.message); return false; }
  }
  function resetModelDraft() {
    $("model-manual").value = "";
    $("output-limit").value = outputLimit;
  }
  const modelDraft = settingsUI.track($("key-form"), {
    snapshot: () => [$("model-manual").value, $("output-limit").value],
    reset: resetModelDraft,
  });
  function openSettings(page = "model", integration) {
    closeSidebar();
    if (!$("settings-dialog").open) {
      settingsChatId = current()?.archived ? null : activeId;
      settingsEfforts = new Map(Object.entries(reasoningByModel));
      if (current()) settingsEfforts.set(current().model, currentEffort());
      $("settings-error").hidden = true;
      const busyNow = isBusy();
      $("model-saved").textContent = busyNow ? "실행 중인 대화의 모델 변경은 완료 후 가능합니다. 화면·키·정책은 바로 변경할 수 있습니다." : "";
      $("model-id").value = current()?.model || defaultModel;
      $("model-search").value = "";
      modelDraft.reset();
      drawModels();
      loadEfforts($("model-id").value);
      syncSettingsBusyLock();
      $("settings-dialog").showModal();
    }
    settingsUI.show(page, integration);
  }
  function syncSettingsBusyLock() {
    const locked = !!settingsChatId && isBusy(chats.find(c => c.id === settingsChatId));
    const form = $("key-form");
    if (!form) return;
    for (const el of form.querySelectorAll('input[type="radio"], #reasoning-effort, #output-limit, #model-manual, #save-key')) {
      el.disabled = locked || modelSaving;
    }
  }

  async function loadEfforts(model) {
    $("model-provider-fact").textContent = model ? providerLabel(model) : "—";
    const ticket = ++effortTicket;
    effortReady = false; $("reasoning-effort").disabled = true;
    $("reasoning-hint").textContent = "불러오는 중…";
    try {
      if (!effortProfiles.has(model)) effortProfiles.set(model, await readJSON("/api/reasoning?model=" + encodeURIComponent(model)));
      if (ticket !== effortTicket) return;
      const profile = effortProfiles.get(model), chosen = settingsEfforts.get(model) || "default";
      const levels = ["default", ...profile.levels];
      const select = $("reasoning-effort"); select.replaceChildren();
      if (!levels.includes(chosen)) {
        const option = document.createElement("option"); option.value = chosen; option.textContent = chosen + " · 미지원";
        option.selected = true; option.disabled = true; select.append(option);
      }
      for (const value of levels) {
        const option = document.createElement("option"); option.value = value;
        option.textContent = effortLabels[value] + (value === "default" ? "" : ` · ${value}`);
        option.selected = value === chosen; select.append(option);
      }
      select.disabled = (profile.known && !profile.levels.length && chosen === "default")
        || (!!settingsChatId && isBusy(chats.find(c => c.id === settingsChatId)));
      $("reasoning-hint").textContent = profile.known
        ? profile.levels.length ? "다음 응답부터 적용됩니다." : "이 모델은 추론 수준을 선택할 수 없습니다."
        : "이 모델의 지원 수준을 확인할 수 없습니다.";
      effortReady = true;
    } catch (error) { $("reasoning-hint").textContent = error.message; }
  }

  const excludedModelVariant = /(?:^|[-_:])(?:live|healthcare|tts|transcrib\w*|transcription|whisper|audio|realtime|embedding\w*|image\w*|moderation|dall-e|sora|speech|voice|instruct|rerank|search-api)(?:$|[-_.:])/i;
  function isDisplayedModel(model) {
    const id = String(model || "").trim().toLowerCase();
    if (!id) return false;
    if (id.startsWith("local/")) return true;
    if (excludedModelVariant.test(id)) return false;
    const gpt = id.match(/^gpt-(\d+)(?:\.(\d+))?(?:[-.]|$)/);
    if (gpt) return Number(gpt[1]) >= 6;
    const claude = id.match(/^claude-(fable|mythos|opus|sonnet|haiku)-(?:(preview)|(\d+)(?:[-.](\d+))?)(?:[-.]|$)/);
    if (claude) {
      if (claude[2] === "preview") return claude[1] === "mythos" || claude[1] === "fable";
      return Number(claude[3]) >= 5;
    }
    return false;
  }
  function modelSortKey(model) {
    const id = String(model || "").toLowerCase();
    const gpt = id.match(/^gpt-(\d+)(?:\.(\d+))?(?:-([a-z]+))?/);
    if (gpt) {
      const tier = { astra: 4, sol: 3, terra: 2, luna: 1 }[gpt[3]] || 0;
      return [Number(gpt[1]), Number(gpt[2] || 0), tier, id];
    }
    const claude = id.match(/^claude-(fable|mythos|opus|sonnet|haiku)-(\d+)(?:[-.](\d+))?/);
    if (claude) {
      const tier = { mythos: 5, opus: 4, fable: 3, sonnet: 2, haiku: 1 }[claude[1]] || 0;
      return [Number(claude[2]), Number(claude[3] || 0), tier, id];
    }
    return [0, 0, 0, id];
  }
  function sortModelsNewest(models) {
    return [...models].sort((a, b) => {
      const ka = modelSortKey(a), kb = modelSortKey(b);
      for (let i = 0; i < 3; i++) if (kb[i] !== ka[i]) return kb[i] - ka[i];
      return a.localeCompare(b);
    });
  }
  window.GPTModelFilter = { isDisplayedModel, sortModelsNewest };
  function drawModels() {
    const selected = $("model-id").value;
    const query = $("model-search").value.trim().toLowerCase();
    const list = $("model-list");
    const focused = list.contains(document.activeElement) ? document.activeElement.value : null;
    const all = modelData?.models || [];
    const filteredIds = [...new Set([selected, ...all.map(model => model.id)])]
      .filter(model => model && (model === selected || isDisplayedModel(model)));
    const names = filteredIds.filter(model => model.toLowerCase().includes(query));
    const recent = [...new Set([selected, ...prefs.recentModels])].filter(model => names.includes(model));
    list.replaceChildren();
    function group(title, models) {
      const options = document.createElement("div"), heading = document.createElement("span");
      options.className = "settings-model-group";
      options.setAttribute("role", "group"); options.setAttribute("aria-label", title);
      heading.textContent = title;
      options.append(heading);
      for (const model of models) {
        const label = document.createElement("label"), radio = document.createElement("input");
        label.className = "settings-model-option";
        radio.type = "radio"; radio.name = "account-model"; radio.value = model; radio.checked = model === selected;
        radio.disabled = modelSaving || (!!settingsChatId && isBusy(chats.find(c => c.id === settingsChatId)));
        label.append(radio, document.createTextNode(model));
        options.append(label);
      }
      return options;
    }
    const groups = [
      ["최근 사용", recent],
      ["Local AI", names.filter(model => providerFor(model) === "local" && !recent.includes(model))],
      ["OpenAI", sortModelsNewest(names.filter(model => providerFor(model) === "openai" && !recent.includes(model)))],
      ["Anthropic", sortModelsNewest(names.filter(model => providerFor(model) === "anthropic" && !recent.includes(model)))],
    ];
    for (const [title, models] of groups) if (models.length) list.append(group(title, models));
    if (!names.length) list.textContent = "검색 결과가 없습니다.";
    if (focused) [...list.querySelectorAll("input")].find(input => input.value === focused)?.focus({preventScroll:true});
    const note = $("models-status");
    note.classList.toggle("is-error", !!modelError);
    note.textContent = modelError || (modelData ? filteredIds.length + "개 최신 모델을 표시합니다. (GPT-6+ · Claude 5+ · Local AI)"
      : configured || claudeConfigured || localConfigured ? "모델 목록을 불러오는 중입니다." : "공급자 키 또는 로컬 AI 서버를 연결하면 모델 목록을 가져옵니다.");
    $("refresh-models").disabled = !configured && !claudeConfigured && !localConfigured;
    $("refresh-models").title = $("refresh-models").disabled ? "공급자 키 또는 로컬 AI 서버를 먼저 연결하세요." : "";
  }
  async function loadModels(refresh = false) {
    if (!configured&&!claudeConfigured&&!localConfigured) { drawModels(); return; }
    const ticket = ++modelTicket;
    $("refresh-models").disabled = true;
    modelError = "";
    if (refresh) modelData = null;
    drawModels();
    try {
      const data = refresh ? await api("/api/models", {}) : await readJSON("/api/models");
      if (ticket !== modelTicket) return;
      modelData = data;
      if(data.provider_errors)modelError=Object.values(data.provider_errors).join(" · ");
    } catch (error) {
      if (ticket !== modelTicket) return;
      modelData = null; modelError = error.message;
    } finally {
      if (ticket === modelTicket) { $("refresh-models").disabled = false; drawModels(); renderQuickModelList(); }
    }
  }
  window.addEventListener("gpt-anthropic-key",async event=>{
    claudeConfigured=event.detail.configured;
    effortProfiles.clear();
    await loadModels(true);
    loadEfforts($("model-id").value);
    updateControls();
  });
  window.addEventListener("gpt-local-ai-key",async event=>{
    localConfigured=event.detail.configured;
    effortProfiles.clear();
    await loadModels(true);
    loadEfforts($("model-id").value);
    updateControls();
    window.GPTContextMeter?.refresh?.();
  });
  window.addEventListener("gpt-local-model-ready", async () => {
    await loadModels(false);
    window.GPTContextMeter?.refresh?.();
    renderQuickModelList();
    updateControls();
  });
  window.GPTLocalLoader?.registerControlsHook?.(() => {
    updateControls();
    renderQuickModelList();
  });
  async function saveEnteredKey() {
    const key = $("api-key").value.trim();
    if (!key) return false;
    await api("/api/key", {key});
    $("api-key").value = ""; setKeyState(true);
    modelData = null; modelError = ""; ++modelTicket;
    return true;
  }
  $("model-search").addEventListener("input", drawModels);
  let modelSaving = false;
  async function storeModel(model, effort, limit) {
    if (modelSaving) return false;
    modelSaving = true;
    const panel = $("key-form");
    $("settings-error").hidden = true;
    $("model-saved").textContent = "저장 중…";
    for (const input of panel.querySelectorAll('input[type="radio"], select, [type="submit"]')) input.disabled = true;
    try {
      const settings = await api("/api/settings", {model, reasoning_effort:effort, max_output_tokens:limit});
      defaultModel = settings.model;
      outputLimit = settings.max_output_tokens;
      reasoningByModel = settings.reasoning_by_model;
      const chat = chats.find(item => item.id === settingsChatId);
      if (chat) {
        await syncChat(chat);
        const proposed = {...chat, model:defaultModel, provider:providerFor(defaultModel), reasoning_effort:effort};
        await saveChat(proposed);
        Object.assign(chat, proposed);
      }
      settingsEfforts.set(model, effort);
      $("model-id").value = defaultModel;
      prefs.recentModels = [model, ...prefs.recentModels.filter(item => item !== model)].slice(0, 5);
      storePrefs();
      updateModelLabels();
      window.GPTContextMeter?.refresh?.(model);
      window.GPTLocalLoader?.syncModel?.(model, { autoLoad: true, forceProbe: true, resetHold: true });
      $("model-saved").textContent = "저장됨";
      return true;
    } catch (error) {
      $("model-saved").textContent = "";
      $("settings-error").textContent = error.message;
      $("settings-error").hidden = false;
      return false;
    } finally {
      modelSaving = false;
      $("save-key").disabled = false;
      drawModels();
      loadEfforts($("model-id").value);
      renderQuickModelList();
      renderQuickEffortPills();
    }
  }
  let quickEffortTicket = 0;
  function closeQuickModelPopover() {
    const pop = $("quick-model-popover");
    if (!pop || pop.hidden) return;
    pop.hidden = true;
    $("open-model-settings")?.setAttribute("aria-expanded", "false");
  }
  function quickLocked() {
    return !!settingsChatId && isBusy(chats.find(c => c.id === settingsChatId));
  }
  function setQuickStatus(text, isError = false) {
    const el = $("quick-model-status");
    if (!el) return;
    el.textContent = text || "";
    el.dataset.error = String(!!isError);
  }
  async function renderQuickEffortPills(targetModel) {
    const host = $("quick-effort-pills");
    const hint = $("quick-effort-hint");
    if (!host || $("quick-model-popover")?.hidden) return;
    const model = targetModel || current()?.model || defaultModel;
    const ticket = ++quickEffortTicket;
    host.replaceChildren();
    hint.textContent = "불러오는 중…";
    try {
      if (!effortProfiles.has(model)) {
        effortProfiles.set(model, await readJSON("/api/reasoning?model=" + encodeURIComponent(model)));
      }
      if (ticket !== quickEffortTicket) return;
      const profile = effortProfiles.get(model);
      const chosen = current()?.model === model ? currentEffort() : (settingsEfforts.get(model) || reasoningByModel[model] || "default");
      const levels = ["default", ...(profile.levels || [])];
      if (!levels.includes(chosen)) levels.push(chosen);
      const disabledAll = modelSaving || quickLocked() || (profile.known && !profile.levels.length && chosen === "default");
      host.replaceChildren();
      for (const value of levels) {
        const btn = document.createElement("button");
        btn.type = "button";
        btn.className = "quick-effort-pill";
        btn.textContent = value === "default" ? "기본" : (effortLabels[value] || value);
        btn.title = effortLabels[value] || value;
        btn.setAttribute("aria-pressed", String(value === chosen));
        btn.disabled = disabledAll || (value !== "default" && profile.known && !profile.levels.includes(value));
        btn.addEventListener("click", async () => {
          if (value === chosen) return;
          setQuickStatus("저장 중…");
          const ok = await storeModel(model, value, outputLimit);
          if (ok) setQuickStatus("적용됨 · " + (effortLabels[value] || value));
          else setQuickStatus($("settings-error")?.textContent || "저장 실패", true);
        });
        host.append(btn);
      }
      hint.textContent = quickLocked()
        ? "진행 중인 작업이 끝난 뒤 변경할 수 있습니다."
        : (profile.known && !profile.levels.length ? "이 모델은 추론 수준 선택을 지원하지 않습니다." : "");
    } catch (error) {
      if (ticket === quickEffortTicket) hint.textContent = error.message || "추론 수준을 불러오지 못했습니다.";
    }
  }
  function renderQuickModelList() {
    const list = $("quick-model-list");
    if (!list || $("quick-model-popover")?.hidden) return;
    const selected = current()?.model || defaultModel;
    const query = ($("quick-model-search")?.value || "").trim().toLowerCase();
    const all = modelData?.models || [];
    const names = [...new Set([selected, defaultModel, ...prefs.recentModels, ...all.map(m => m.id)])]
      .filter(m => m && (m === selected || isDisplayedModel(m)))
      .filter(m => m.toLowerCase().includes(query));
    const recent = [...new Set([selected, ...prefs.recentModels])].filter(m => names.includes(m));
    const groups = [
      ["최근 사용", recent],
      ["Local AI", names.filter(m => providerFor(m) === "local" && !recent.includes(m))],
      ["OpenAI", sortModelsNewest(names.filter(m => providerFor(m) === "openai" && !recent.includes(m)))],
      ["Anthropic", sortModelsNewest(names.filter(m => providerFor(m) === "anthropic" && !recent.includes(m)))],
    ];
    list.replaceChildren();
    const locked = modelSaving || quickLocked();
    let count = 0;
    for (const [title, models] of groups) {
      if (!models.length) continue;
      const heading = document.createElement("div");
      heading.className = "quick-model-group-title";
      heading.textContent = title;
      list.append(heading);
      for (const model of models) {
        count++;
        const btn = document.createElement("button");
        btn.type = "button";
        btn.className = "quick-model-option";
        btn.setAttribute("role", "option");
        btn.setAttribute("aria-selected", String(model === selected));
        btn.disabled = locked;
        const nameSpan = document.createElement("span");
        nameSpan.textContent = model;
        btn.append(nameSpan);
        const rightMeta = document.createElement("span");
        rightMeta.className = "quick-model-meta";
        if (providerFor(model) === "local") {
          const entry = all.find(m => m.id === model);
          const loadedSet = window.GPTLocalLoader?.getLoadedSet?.() || new Set();
          const isLoaded = loadedSet.size ? loadedSet.has(model.toLowerCase()) : entry?.loaded === true;
          if (isLoaded || window.GPTLocalLoader?.isOnDemandEnabled?.()) {
            const pill = document.createElement("small");
            pill.className = "quick-model-state" + (isLoaded ? " is-ready" : "");
            pill.textContent = isLoaded ? "준비됨" : "대기";
            rightMeta.append(pill);
          }
        }
        if (model === selected) {
          const chk = document.createElement("span");
          chk.className = "quick-model-check";
          chk.textContent = "✓";
          chk.setAttribute("aria-hidden", "true");
          rightMeta.append(chk);
        }
        if (rightMeta.childNodes.length) btn.append(rightMeta);
        btn.addEventListener("click", async () => {
          if (model === selected) return;
          setQuickStatus("모델 변경 중…");
          const nextEffort = settingsEfforts.get(model) || reasoningByModel[model] || "default";
          const ok = await storeModel(model, nextEffort, outputLimit);
          if (ok) setQuickStatus("적용됨 · " + model);
          else setQuickStatus($("settings-error")?.textContent || "저장 실패", true);
        });
        list.append(btn);
      }
    }
    if (!count) {
      const empty = document.createElement("p");
      empty.className = "setting-help";
      empty.style.margin = "6px";
      empty.textContent = "일치하는 모델이 없습니다.";
      list.append(empty);
    }
  }
  async function toggleQuickModelPopover() {
    const pop = $("quick-model-popover");
    if (!pop) { openSettings(); return; }
    if (!pop.hidden) { closeQuickModelPopover(); return; }
    settingsChatId = current()?.archived ? null : activeId;
    settingsEfforts = new Map(Object.entries(reasoningByModel));
    if (current()) settingsEfforts.set(current().model, currentEffort());
    $("quick-model-search").value = "";
    setQuickStatus(quickLocked() ? "작업 완료 후 변경 가능" : "");
    pop.hidden = false;
    $("open-model-settings")?.setAttribute("aria-expanded", "true");
    renderQuickModelList();
    renderQuickEffortPills();
    if (!modelData && (configured || claudeConfigured || localConfigured)) loadModels(false);
    $("quick-model-search")?.focus();
  }
  $("model-list").addEventListener("change", event => {
    if (event.target.name !== "account-model") return;
    const model = event.target.value;
    storeModel(model, settingsEfforts.get(model) || "default", outputLimit);
  });
  $("reasoning-effort").addEventListener("change", event => {
    if (effortReady) storeModel($("model-id").value, event.target.value, outputLimit);
  });
  $("refresh-models").addEventListener("click", async () => {
    $("refresh-models").disabled = true;
    try { await loadModels(true); }
    catch (error) { modelError = error.message; drawModels(); }
    finally { $("refresh-models").disabled = false; }
  });

  const number = value => Number(value).toLocaleString("ko-KR");
  const fmtUsd = value => {
    const n = Number(value);
    if (!Number.isFinite(n) || n < 0) return "—";
    if (n === 0) return "$0.00";
    return n < 0.01 ? `$${n.toFixed(4)}` : `$${n.toFixed(2)}`;
  };
  const purposeLabels = {chat:"대화·도구 실행", compaction:"문맥 정리", memory_organization:"메모리 정리",
    web_search:"웹 검색", verification:"검증", embeddings:"임베딩",
    persistent_eval:"Persistent 평가", persistent_wrapup:"Persistent 정리",
    other:"기타", unclassified:"미분류"};
  let usageTicket = 0;
  function usageRow(row, title) {
    const item = document.createElement("li"), name = document.createElement("div"), details = document.createElement("small");
    name.textContent = title;
    if (row.background) {
      const badge = document.createElement("span");
      badge.className = "badge";
      badge.textContent = "자동 처리";
      name.append(" ", badge);
    }
    const costPart = row.estimated_usd > 0 ? ` · 추정 ${fmtUsd(row.estimated_usd)}` : "";
    details.textContent = `입력 ${number(row.input_tokens)} · 출력 ${number(row.output_tokens)} · 요청 ${number(row.requests)}건${costPart}`;
    const cache = document.createElement("small");
    const measured = row.cache_measured_input_tokens;
    let rate = "캐시 적중률 —";
    if (measured > 0) {
      const percent = (100 * row.cached_input_tokens / measured).toLocaleString("ko-KR", {maximumFractionDigits:1});
      rate = `캐시 적중률 ${percent}% · 읽기 ${number(row.cached_input_tokens)} / 측정 입력 ${number(measured)}`;
    }
    if (row.cache_creation_input_tokens > 0) rate += " · 쓰기 " + number(row.cache_creation_input_tokens);
    cache.textContent = rate;
    item.append(name, details, cache);
    return item;
  }
  async function loadLocalUsage() {
    const ticket = ++usageTicket, period = $("usage-window").value;
    const current = await readJSON("/api/usage/local");
    const usage = period === "current" ? current : await readJSON("/api/usage/local?period=previous");
    if (ticket !== usageTicket) return;
    $("usage-badge").textContent = number(current.total_tokens) + " 토큰";
    $("usage-badge").title = current.period + " · 이 인스턴스에 기록된 토큰";
    for (const [id, key] of [["local-input","input_tokens"],["local-output","output_tokens"],["local-total","total_tokens"],["local-requests","requests"]]) $(id).textContent = number(usage[key]);
    if ($("local-cost")) $("local-cost").textContent = fmtUsd(usage.estimated_usd ?? 0);
    $("usage-period").textContent = usage.period + " · UTC";
    function draw(id, rows) {
      if (!rows.length) {
        const empty = document.createElement("li");
        empty.textContent = "이 기간에 기록된 요청이 없습니다.";
        rows.push(empty);
      }
      $(id).replaceChildren(...rows);
    }
    draw("usage-by-purpose", (usage.by_purpose || []).map(row => usageRow(row, purposeLabels[row.purpose] || "기타")));
    draw("usage-by-model", (usage.by_model || []).map(row => usageRow(row, providerLabel(row.model) + " · " + row.model)));
    $("local-usage-note").textContent = `${new Date(usage.started_at).toLocaleDateString("ko-KR")} 기록 시작 · 공급자가 토큰 사용량을 반환한 요청 기준`;
  }
  function drawOrganization(data) {
    const saved = data.status !== "admin_required";
    $("organization-status").textContent = !saved ? "관리자 키 필요" : data.status === "ok" ? data.period + " · UTC" : "조회 오류";
    setAdminState(saved, "사용량 확인");
    const cost = data.costs;
    $("org-cost").textContent = cost === null ? "—" : !Object.keys(cost).length ? "$0.00" : Object.entries(cost).map(([currency,value]) => {
      return new Intl.NumberFormat("ko-KR", {style:"currency", currency:currency.toUpperCase(), minimumFractionDigits:2, maximumFractionDigits:4}).format(Number(value));
    }).join(" · ");
    $("costs-note").textContent = data.costs_error || (saved ? "조직 전체 · 반영 지연 가능" : "관리자 키로 조회");
    $("org-tokens").textContent = data.usage ? number(data.usage.total_tokens) : "—";
    $("org-requests").textContent = data.usage ? number(data.usage.requests) : "—";
    $("org-token-details").textContent = data.usage ? `입력 ${number(data.usage.input_tokens)} · 출력 ${number(data.usage.output_tokens)}` : "";
    $("org-usage-note").textContent = data.usage_error || (data.usage ? "텍스트 집계 · 반영 지연 가능" : "관리자 키로 조회");
    $("usage-updated").textContent = data.fetched_at ? new Date(data.fetched_at).toLocaleTimeString("ko-KR",{hour:"2-digit",minute:"2-digit"}) + " 조회" : "";
  }
  async function loadAgentUsage() {
    if (!await window.GPTAgent.ready) return;
    const usage = await window.GPTAgent.api("/api/agent/usage");
    $("agent-usage-summary").textContent = `기록 ${usage.receipts.length}건 · 사용량 미확인 ${usage.unknown_requests}건 · 최근 기록`;
    $("agent-usage-list").replaceChildren(...usage.receipts.slice(0, 60).map(row => {
      const item = document.createElement("li");
      const measured=row.usage.input_tokens_details?.cached_tokens ?? row.usage.cached_input_tokens;
      const cache=Number.isInteger(measured)&&row.usage.input_tokens ? " · 캐시 "+Math.round(100*measured/row.usage.input_tokens)+"%" : "";
      item.textContent = `${row.worker ? "하위 에이전트 · "+row.worker : row.purpose} · ${row.model} · ${row.usage.total_tokens ?? "미확인"} 토큰${cache}`;
      return item;
    }));
  }
  async function refreshUsage(force = false) {
    if (usageBusy) return;
    usageBusy = true; $("refresh-usage").disabled = true; $("save-admin-key").disabled = true;
    $("delete-admin-key").disabled = true; $("usage-error").hidden = true;
    $("organization-status").textContent = "조회 중…";
    $("org-cost").textContent = "—"; $("org-tokens").textContent = "—"; $("org-requests").textContent = "—";
    try {
      const results = await Promise.allSettled([loadLocalUsage(), api("/api/usage/organization", {refresh:force}), loadAgentUsage()]);
      if (results[1].status === "fulfilled") drawOrganization(results[1].value);
      else { $("organization-status").textContent = "조회 실패"; throw results[1].reason; }
      if (results[0].status === "rejected") throw results[0].reason;
    } catch (error) {
      $("usage-error").textContent = error.message; $("usage-error").hidden = false;
    } finally {
      usageBusy = false; $("refresh-usage").disabled = false; $("save-admin-key").disabled = false;
      $("delete-admin-key").disabled = false;
    }
  }
  window.addEventListener("gpt-verification-usage",()=>loadLocalUsage().catch(()=>{}));
  $("usage").addEventListener("click", () => { closeSidebar(); $("usage-dialog").showModal(); refreshUsage(); });
  $("close-usage").addEventListener("click", () => $("usage-dialog").close());
  $("refresh-usage").addEventListener("click", () => refreshUsage(true));
  $("usage-window").addEventListener("change", async () => {
    try {
      await loadLocalUsage();
      $("usage-error").hidden = true;
    } catch (error) {
      $("usage-error").textContent = error.message;
      $("usage-error").hidden = false;
    }
  });
  const adminKeyDraft = settingsUI.track($("admin-key-form"));
  function setAdminState(saved, message) {
    settingsUI.checked($("admin-key-checked"), $("admin-key-status"), saved, message);
    $("delete-admin-key").hidden = !saved;
  }
  $("admin-key-form").onsubmit = async event => {
    event.preventDefault();
    $("save-admin-key").disabled = true;
    $("admin-key-error").hidden = true;
    try {
      await api("/api/admin-key", {key:$("admin-key").value.trim()});
      adminKeyDraft.reset();
      setAdminState(true, "저장됨");
    } catch (error) { $("admin-key-error").textContent = error.message; $("admin-key-error").hidden = false; }
    finally { $("save-admin-key").disabled = false; }
  };
  $("delete-admin-key").onclick = async () => {
    if (!await confirmAction("관리자 키 삭제", "이 서버에 저장한 관리자 키를 삭제할까요?")) return;
    try {
      await api("/api/admin-key/delete", {});
      adminKeyDraft.reset();
      setAdminState(false, "삭제됨");
    } catch (error) { $("admin-key-error").textContent = error.message; $("admin-key-error").hidden = false; }
  };
  const confirmAction = settingsUI.confirm;
  async function copy(text, button, label = "복사됨 ✓") {
    try {
      await navigator.clipboard.writeText(text);
      const old = button.textContent;
      button.textContent = label;
      setTimeout(() => { button.textContent = old; }, 1600);
    } catch { toast("복사하지 못했습니다. 텍스트를 선택한 뒤 Ctrl+C로 복사하세요."); }
  }
  function actionButton(text, action) {
    const button = document.createElement("button");
    button.type = "button";
    button.textContent = text;
    button.addEventListener("click", () => action(button));
    return button;
  }
  function chatSource(href) {
    const match=href.match(/^\/\?chat_id=([a-f0-9-]{36})(?:&message_id=([a-f0-9-]{36}))?$/i);
    return match?{chat_id:match[1],message_id:match[2]}:null;
  }
  function extractMath(source) {
    if (!window.katex || typeof source !== "string" || !/[\$\\]/.test(source)) {
      return { text: source, blocks: [] };
    }
    const blocks = [];
    const tokenFor = (expr, display, raw, strict = false) => {
      const idx = blocks.length;
      blocks.push({ expr, display, raw, strict });
      return `GPTMATHTOKEN${idx}END`;
    };
    let out = "", i = 0;
    const n = source.length;
    while (i < n) {
      // Preserve fenced code blocks untouched
      if ((i === 0 || source[i - 1] === "\n") && (source.startsWith("```", i) || source.startsWith("~~~", i))) {
        const ch = source[i];
        let j = i;
        while (j < n && source[j] === ch) j++;
        const fence = source.slice(i, j);
        const closeRe = new RegExp(`\\n${ch}{${fence.length},}[ \\t]*(?=\\n|$)`);
        const rest = source.slice(j);
        const m = closeRe.exec(rest);
        if (m) {
          out += source.slice(i, j + m.index + m[0].length);
          i = j + m.index + m[0].length;
        } else {
          out += source.slice(i);
          break;
        }
        continue;
      }
      // Preserve inline code spans untouched
      if (source[i] === "`") {
        let j = i;
        while (j < n && source[j] === "`") j++;
        const ticks = source.slice(i, j);
        const end = source.indexOf(ticks, j);
        if (end >= 0) {
          out += source.slice(i, end + ticks.length);
          i = end + ticks.length;
          continue;
        }
      }
      // Display math: $$...$$
      if (source[i] === "$" && source[i + 1] === "$" && source[i - 1] !== "\\") {
        let end = source.indexOf("$$", i + 2);
        while (end >= 0 && source[end - 1] === "\\") end = source.indexOf("$$", end + 2);
        if (end > i + 2) {
          const expr = source.slice(i + 2, end).trim();
          if (expr) {
            out += tokenFor(expr, true, source.slice(i, end + 2));
            i = end + 2;
            continue;
          }
        }
      }
      // Display math: \[...\]
      if (source[i] === "\\" && source[i + 1] === "[" && source[i - 1] !== "\\") {
        const end = source.indexOf("\\]", i + 2);
        if (end > i + 2) {
          const expr = source.slice(i + 2, end).trim();
          if (expr) {
            out += tokenFor(expr, true, source.slice(i, end + 2));
            i = end + 2;
            continue;
          }
        }
      }
      // Inline math: \(...\)
      if (source[i] === "\\" && source[i + 1] === "(" && source[i - 1] !== "\\") {
        const end = source.indexOf("\\)", i + 2);
        if (end > i + 2) {
          const expr = source.slice(i + 2, end).trim();
          if (expr && !expr.includes("\n\n")) {
            out += tokenFor(expr, false, source.slice(i, end + 2));
            i = end + 2;
            continue;
          }
        }
      }
      // Inline math: single-line $...$ (avoiding currency like "$50 to $100" or "$50이며 변수는 $x$")
      if (source[i] === "$" && source[i + 1] !== "$" && source[i - 1] !== "\\" && source[i + 1] && !/\s/.test(source[i + 1])) {
        let end = -1;
        for (let k = i + 1; k < n; k++) {
          if (source[k] === "\n") break;
          if (source[k] === "$" && source[k - 1] !== "\\") {
            if (!/\s/.test(source[k - 1]) && !/\d/.test(source[k + 1] || "")) {
              end = k;
            }
            // Never jump over another unescaped '$' into a later formula.
            break;
          }
        }
        if (end > i + 1) {
          const expr = source.slice(i + 1, end);
          const looksCurrency = /^\d[\d,.]*(?:[\uAC00-\uD7AF]|\s+[a-zA-Z\uAC00-\uD7AF]|\s*(?:원|달러|불|USD|KRW|EUR|GBP|JPY|to|and|~)\b)/i.test(expr);
          if (!looksCurrency) {
            out += tokenFor(expr, false, source.slice(i, end + 1), true);
            i = end + 1;
            continue;
          }
        }
      }
      out += source[i++];
    }
    return { text: out, blocks };
  }
  function restoreMath(target, blocks) {
    if (!blocks.length) return;
    const walker = document.createTreeWalker(target, NodeFilter.SHOW_TEXT);
    const nodes = [];
    let node;
    while ((node = walker.nextNode())) {
      if (node.parentElement?.closest("pre, code")) continue;
      if (node.nodeValue && node.nodeValue.includes("GPTMATHTOKEN")) nodes.push(node);
    }
    const tokenRe = /GPTMATHTOKEN(\d+)END/g;
    for (const textNode of nodes) {
      const value = textNode.nodeValue;
      let last = 0, match;
      const frag = document.createDocumentFragment();
      tokenRe.lastIndex = 0;
      while ((match = tokenRe.exec(value)) !== null) {
        if (match.index > last) frag.append(document.createTextNode(value.slice(last, match.index)));
        const item = blocks[Number(match[1])];
        if (item && window.katex) {
          try {
            const html = window.katex.renderToString(item.expr, {
              displayMode: item.display,
              throwOnError: !!item.strict,
              strict: false,
              trust: false,
              maxExpand: 1000,
            });
            const holder = document.createElement(item.display ? "div" : "span");
            holder.className = item.display ? "math-display" : "math-inline";
            holder.innerHTML = html;
            frag.append(holder);
          } catch {
            frag.append(document.createTextNode(item.raw));
          }
        } else if (item) {
          frag.append(document.createTextNode(item.raw));
        }
        last = match.index + match[0].length;
      }
      if (last < value.length) frag.append(document.createTextNode(value.slice(last)));
      textNode.replaceWith(frag);
    }
  }
  const URL_TOKEN_RE = /(?:https?:\/\/|www\.[a-zA-Z0-9-]+(?:\.[a-zA-Z0-9-]+)+)[^\s<>"'`]+/g;
  function trimUrlTail(raw) {
    let clean = raw;
    let tail = "";
    // First split at the earliest Korean/CJK/fullwidth character so Korean particles (예: "에서", ")를") never corrupt URLs.
    const cjkIdx = clean.search(/[\u3000-\u303F\u3040-\u30FF\u3400-\u9FFF\uAC00-\uD7AF\uFF00-\uFFEF]/);
    if (cjkIdx > 0) {
      tail = clean.slice(cjkIdx) + tail;
      clean = clean.slice(0, cjkIdx);
    }
    while (clean.length > 0) {
      const last = clean[clean.length - 1];
      if (/[.,;:!?'"""''›»]/.test(last)) {
        tail = last + tail;
        clean = clean.slice(0, -1);
        continue;
      }
      const pairs = { ")": "(", "]": "[", "}": "{" };
      if (pairs[last]) {
        const open = pairs[last];
        const opens = clean.split(open).length - 1;
        const closes = clean.split(last).length - 1;
        if (closes > opens) {
          tail = last + tail;
          clean = clean.slice(0, -1);
          continue;
        }
      }
      break;
    }
    return { clean, tail };
  }
  function normalizeExternalUrl(raw) {
    if (typeof raw !== "string" || !raw) return null;
    if (/^https?:\/\/[^\s/$.?#].[^\s]*$/i.test(raw)) return raw;
    if (/^www\.[a-zA-Z0-9-]+(?:\.[a-zA-Z0-9-]+)+(?:\/[^\s]*)?$/i.test(raw)) return "https://" + raw;
    return null;
  }
  function cleanAutolink(link) {
    const text = (link.textContent || "").trim();
    if (!/^(?:https?:\/\/|www\.)/i.test(text)) return;
    const rawHref = (link.getAttribute("href") || "").trim();
    let decodedHref = rawHref;
    try { decodedHref = decodeURI(rawHref); } catch {}
    // Only trim GFM autolinks whose href mirrors their text (including percent-encoded trailing Korean particles).
    const isAutolink = rawHref === text
      || decodedHref === text
      || rawHref === "http://" + text
      || decodedHref === "http://" + text
      || rawHref === "https://" + text
      || decodedHref === "https://" + text
      || rawHref === text + "/"
      || decodedHref === text + "/";
    if (!isAutolink) return;
    // Preserve explicit Unicode path segments (e.g. https://ko.wikipedia.org/wiki/파이썬) that follow '/'.
    const cjkIdx = text.search(/[\u3000-\u303F\u3040-\u30FF\u3400-\u9FFF\uAC00-\uD7AF\uFF00-\uFFEF]/);
    if (cjkIdx > 0 && text[cjkIdx - 1] === "/" && rawHref !== text) return;
    const { clean, tail } = trimUrlTail(text);
    const url = normalizeExternalUrl(clean);
    if (!url) return;
    if (tail) {
      link.textContent = clean;
      link.setAttribute("href", url);
      link.after(document.createTextNode(tail));
    } else if (/^www\./i.test(text) && /^http:\/\//i.test(rawHref)) {
      link.setAttribute("href", url);
    }
  }
  function linkifyUrls(target, { includeInlineCode = true } = {}) {
    if (includeInlineCode) {
      for (const code of [...target.querySelectorAll("code")]) {
        if (code.closest("pre, a")) continue;
        const raw = (code.textContent || "").trim();
        if (!raw || raw.length > 4096 || /\s/.test(raw)) continue;
        const { clean, tail } = trimUrlTail(raw);
        if (tail) continue;
        const url = normalizeExternalUrl(clean);
        if (!url) continue;
        const anchor = document.createElement("a");
        anchor.href = url;
        anchor.target = "_blank";
        anchor.rel = "noopener noreferrer";
        anchor.className = "external-code-link";
        anchor.title = url + " · 새 창에서 열기";
        code.before(anchor);
        anchor.append(code);
      }
    }
    const walker = document.createTreeWalker(target, NodeFilter.SHOW_TEXT);
    const textNodes = [];
    let currentNode;
    while ((currentNode = walker.nextNode())) {
      if (currentNode.parentElement?.closest("pre, code, a, script, style, .katex")) continue;
      if (currentNode.nodeValue && /(?:https?:\/\/|www\.)/i.test(currentNode.nodeValue)) {
        textNodes.push(currentNode);
      }
    }
    for (const node of textNodes) {
      const value = node.nodeValue;
      URL_TOKEN_RE.lastIndex = 0;
      let last = 0, match, changed = false;
      const frag = document.createDocumentFragment();
      while ((match = URL_TOKEN_RE.exec(value)) !== null) {
        const { clean, tail } = trimUrlTail(match[0]);
        const url = normalizeExternalUrl(clean);
        if (!url) continue;
        changed = true;
        if (match.index > last) frag.append(document.createTextNode(value.slice(last, match.index)));
        const anchor = document.createElement("a");
        anchor.href = url;
        anchor.target = "_blank";
        anchor.rel = "noopener noreferrer";
        anchor.className = "external-link";
        anchor.title = url + " · 새 창에서 열기";
        anchor.textContent = clean;
        frag.append(anchor);
        if (tail) frag.append(document.createTextNode(tail));
        last = match.index + match[0].length;
      }
      if (changed) {
        if (last < value.length) frag.append(document.createTextNode(value.slice(last)));
        node.replaceWith(frag);
      }
    }
  }
  function renderPlainTextWithLinks(target, text) {
    target.textContent = text || "";
    linkifyUrls(target, { includeInlineCode: false });
  }
  window.GPTLinkify = renderPlainTextWithLinks;

  function markdown(target, source, highlight = true, context = null) {
    if (!window.marked || !window.DOMPurify) {
      target.textContent = source;
      showError("Markdown 라이브러리를 읽지 못했습니다. static/vendor 폴더를 확인하세요.");
      return;
    }
    const extracted = extractMath(source);
    const prepared = extracted.text;
    const fileLinks=context&&window.GPTFileLinks?window.GPTFileLinks.parse(prepared):null;
    target.innerHTML = DOMPurify.sanitize(fileLinks?fileLinks.html:marked.parse(prepared, { gfm: true, breaks: false }), {
      USE_PROFILES: { html: true },
      FORBID_TAGS: ["img", "style", "form", "input", "textarea", "button", "iframe", "object", "embed", "video", "audio"],
      FORBID_ATTR: ["style", "id", "name"],
    });
    restoreMath(target, extracted.blocks);
    const fileAnchors=fileLinks?window.GPTFileLinks.bind(target,context,fileLinks.references):new Set();
    const evidenceNumbers = new Map();
    for (const link of [...target.querySelectorAll("a")]) {
      if(fileAnchors.has(link))continue;
      let href = (link.getAttribute("href") || "").trim();
      if (/^www\.[a-zA-Z0-9-]+(?:\.[a-zA-Z0-9-]+)+/i.test(href)) {
        href = "https://" + href;
        link.setAttribute("href", href);
      }
      const chat=chatSource(href);
      if(chat) {
        link.addEventListener('click',event=>{if(event.ctrlKey||event.metaKey)return;event.preventDefault();openSource(chat);});
        continue;
      }
      const verification=href.match(/^\/api\/verification\/([a-f0-9-]+)\/report(?:\?|$)/i);
      const evidence = href.match(window.GPTEvidenceDisplay.reference);
      if(evidence&&window.GPTEvidence) {
        const number = window.GPTEvidenceDisplay.numberFor(evidenceNumbers, href);
        link.title = window.GPTEvidenceDisplay.clean(link.textContent);
        link.setAttribute("aria-label", "근거 " + number + " · " + link.title);
        link.textContent = "[" + number + "]";
        link.classList.add("evidence-chip");
        link.addEventListener("click",event=>{if(event.ctrlKey||event.metaKey)return;event.preventDefault();window.GPTEvidence.openSource(evidence[1],context,evidence[2]);});
        continue;
      }
      if(verification&&window.GPTVerifier) {
        link.addEventListener("click",event=>{if(event.ctrlKey||event.metaKey)return;event.preventDefault();window.GPTVerifier.openJob(verification[1]);});
        continue;
      }
      cleanAutolink(link);
      href = link.getAttribute("href") || "";
      const isExternal = /^(https?:\/\/|mailto:)/i.test(href);
      if (!isExternal && !/^\/api\/(?:artifacts\/[a-f0-9-]+$|files\/download\?|projects\/download\?)/i.test(href)) {
        link.removeAttribute("href");
      } else {
        link.target = "_blank";
        link.rel = "noopener noreferrer";
        if (isExternal) {
          link.classList.add("external-link");
          if (!link.title) link.title = href + " · 새 창에서 열기";
        }
      }
    }
    linkifyUrls(target, { includeInlineCode: true });
    if (context) window.GPTEvidenceDisplay.cleanRendered(target);
    for (const table of target.querySelectorAll("table")) {
      const wrap = document.createElement("div");
      wrap.className = "table-wrap";
      table.before(wrap); wrap.append(table);
    }
    for (const pre of target.querySelectorAll("pre")) {
      const code = pre.querySelector("code");
      if (!code) continue;
      const raw = code.textContent;
      const lang = [...code.classList].find(c => c.startsWith("language-"))?.slice(9) || "text";
      const block = document.createElement("div");
      block.className = "code-block";
      const toolbar = document.createElement("div");
      toolbar.className = "code-toolbar";
      const label = document.createElement("span");
      label.className = "code-language";
      label.textContent = lang;
      const actions = document.createElement("div");
      actions.className = "code-actions";
      const wrap = actionButton("줄바꿈", button => {
        const wrapped = pre.classList.toggle("wrap-code");
        button.textContent = wrapped ? "가로 스크롤" : "줄바꿈";
      });
      const copyCode = actionButton("코드 복사", button => copy(raw, button));
      copyCode.setAttribute("aria-label", lang + " 코드 복사");
      actions.append(wrap, copyCode);
      toolbar.append(label, actions);
      pre.before(block); block.append(toolbar, pre);
      if (highlight && window.hljs && raw.length < 100000 && hljs.getLanguage(lang)) {
        hljs.highlightElement(code);
      }
      window.GPTArtifacts?.enhanceRichCodeBlock?.(block, lang, raw);
    }
  }
  if(window.GPTFileLinks)window.GPTFileLinks.renderPreview=(target,source)=>markdown(target,source);
  window.GPTMarkdown = (target, source, highlight = true, context = null) => markdown(target, source, highlight, context);
  async function forkChatAt(chat, messageId) {
    const idx = chat.messages.findIndex(m => m.id === messageId);
    if (idx < 0) return;
    const idMap = new Map();
    const sliced = chat.messages.slice(0, idx + 1).map(m => {
      const nextId = crypto.randomUUID();
      idMap.set(m.id, nextId);
      return {
        ...structuredClone(m),
        id: nextId,
        status: m.role === "user" ? "complete" : (m.status === "pending" ? "interrupted" : m.status),
      };
    });
    for (const m of sliced) {
      if (m.annotations?.length) {
        m.annotations = m.annotations.map(a => ({
          ...a,
          id: crypto.randomUUID(),
          message_id: idMap.get(a.message_id) || a.message_id,
        }));
      }
    }
    const baseTitle = (chat.title || "새 대화").replace(/\s*\(분기\)$/, "").slice(0, 48);
    const forked = {
      id: crypto.randomUUID(),
      title: `${baseTitle} (분기)`,
      messages: sliced,
      revision: 0,
      shared: chat.shared !== false,
      concepts: [...(chat.concepts || [])],
      model: chat.model || defaultModel,
      reasoning_effort: chat.reasoning_effort || "default",
      run_mode: chat.run_mode || draftRunMode,
    };
    if (typeof chat.subagents === "boolean") forked.subagents = chat.subagents;
    try {
      const sourceProject = window.GPTProjects?.projectForChat?.(chat.id) || null;
      window.GPTProjects?.adoptChat(forked.id, sourceProject);
      const saved = await saveChat(forked);
      Object.assign(forked, saved);
      chats.unshift(forked);
      selectChat(forked.id);
      toast("이 시점에서 새 대화를 분기했습니다.");
    } catch (error) {
      showError(error.message || "대화를 분기하지 못했습니다.");
    }
  }
  function openInlineEdit(article, message, chat) {
    if (isBusy(chat) || article.querySelector(".message-edit-box")) return;
    const content = article.querySelector(".message-content");
    const actions = article.querySelector(".message-actions");
    const box = document.createElement("div");
    box.className = "message-edit-box";
    const ta = document.createElement("textarea");
    ta.className = "message-edit-input";
    ta.rows = Math.min(10, Math.max(2, (message.content || "").split("\n").length + 1));
    ta.value = message.content || "";
    const bar = document.createElement("div");
    bar.className = "message-edit-actions";
    const cancelBtn = actionButton("취소", () => {
      box.remove();
      content.hidden = !message.content && (!!message.attachments?.length || !!message.annotations?.length);
      actions.hidden = false;
    });
    const runBtn = actionButton("저장 후 다시 실행", async () => {
      const nextText = ta.value.trim();
      if (!nextText && !message.attachments?.length && !message.annotations?.length) return;
      runBtn.disabled = true;
      cancelBtn.disabled = true;
      preparations.add(chat.id); updateControls(); renderSidebar();
      try {
        await syncChat(chat);
        const idx = chat.messages.findIndex(m => m.id === message.id);
        if (idx < 0) throw new Error("수정할 메시지를 찾지 못했습니다.");
        chat.messages[idx].content = nextText;
        chat.messages = chat.messages.slice(0, idx + 1);
      } catch (error) {
        chatError(chat, error.message);
        runBtn.disabled = false; cancelBtn.disabled = false;
        return;
      } finally {
        preparations.delete(chat.id); updateControls(); renderSidebar();
      }
      await generate(chat);
    });
    runBtn.className = "primary-button";
    bar.append(cancelBtn, runBtn);
    box.append(ta, bar);
    content.hidden = true;
    actions.hidden = true;
    content.after(box);
    ta.focus();
    ta.setSelectionRange(ta.value.length, ta.value.length);
  }
  function makeMessage(message, chat) {
    const article = document.createElement("article");
    article.className = "message " + message.role;
    article.dataset.messageId = message.id;
    article.dataset.chatId = chat.id;
    if (message.role === "assistant") {
      const heading = document.createElement("div");
      heading.className = "message-heading";
      const avatar = document.createElement("span");
      avatar.className = "message-avatar"; avatar.textContent = "✳";
      const meta = document.createElement("small"); meta.textContent = message.model || chat.model || defaultModel;
      heading.append(avatar, meta); article.append(heading);
    }
    const content = document.createElement("div");
    content.className = "message-content" + (message.role === "assistant" ? " markdown" : "");
    article.append(content);
    updateMessageContent(article, message);
    const actions = document.createElement("div");
    actions.className = "message-actions";
    const copyButton = actionButton("복사", button => copy(
      message.role === "assistant"
        ? window.GPTEvidenceDisplay.copy(message.content)
        : (message.content || window.GPTAnnotations?.formatForLiveText?.("", message.annotations) || ""),
      button,
    ));
    copyButton.title = message.role === "assistant" ? "Markdown 복사" : "메시지 복사";
    actions.append(copyButton);
    if (message.role === "assistant" && !chat.archived && message.status !== "pending") {
      const replyBtn = actionButton("답글", () => window.GPTAnnotations?.replyToMessage?.(message));
      replyBtn.className = "message-reply-btn";
      replyBtn.title = "이 답변을 인용해 답글 달기 (텍스트를 드래그해 부분 답글·주석도 가능)";
      actions.append(replyBtn);
    }
    if (message.role === "user" && !chat.archived) {
      const editBtn = actionButton("수정", () => openInlineEdit(article, message, chat));
      editBtn.className = "message-edit-btn";
      editBtn.title = "이 메시지를 수정하고 여기부터 다시 실행";
      editBtn.disabled = isBusy(chat);
      actions.append(editBtn);
    }
    if (!chat.archived && message.status !== "pending") {
      const forkBtn = actionButton("여기서 분기", () => forkChatAt(chat, message.id));
      forkBtn.className = "message-fork-btn";
      forkBtn.title = "이 메시지까지의 대화로 새 대화 분기 (다른 모델 비교 등에 유용)";
      actions.append(forkBtn);
      if (window.GPTRewind) {
        const rewindBtn = actionButton("되감기", () => window.GPTRewind.open(chat.id, message.id));
        rewindBtn.className = "message-rewind-btn";
        rewindBtn.title = "이 시점으로 대화·파일 되돌리기 (/rewind)";
        rewindBtn.disabled = isBusy(chat);
        actions.append(rewindBtn);
      }
    }
    if (message.role === "assistant") actions.append(window.GPTCheckpoints.button(chat.id, message.id));
    if (message.run_mode === "plan" && message.status === "complete" && !chat.archived) {
      actions.append(actionButton("계획 편집·실행", () => {
        if (isBusy(chat) || activeId !== chat.id) return;
        $("plan-text").value = message.content;
        $("plan-dialog").showModal();
      }));
    }
    if(message.role==="assistant"&&window.GPTVerifier) {
      const verify=actionButton("검증",()=>window.GPTVerifier.open({chatId:chat.id,messageId:message.id}));
      verify.className="message-verify";verify.hidden=!message.content||message.status==="pending";actions.append(verify);
    }
    if (message.role === "assistant" && chat.messages.at(-1)?.id === message.id) {
      const retry = actionButton("다시 생성", async () => {
        if (isBusy(chat)) return;
        preparations.add(chat.id); updateControls(); renderSidebar();
        try { await syncChat(chat); chat.messages.pop(); }
        catch (error) { chatError(chat, error.message); return; }
        finally { preparations.delete(chat.id); updateControls(); renderSidebar(); }
        generate(chat);
      });
      retry.disabled = isBusy(chat);
      actions.append(retry);
    }
    article.append(actions);
    return article;
  }
  function updateMessageContent(article, message) {
    const verify=article.querySelector(".message-verify");
    if(verify)verify.hidden=!message.content||message.status==="pending";
    const meta = article.querySelector(".message-heading small");
    if (meta) {
      meta.textContent = message.model || current()?.model || defaultModel;
      if(providerFor(meta.textContent)==="anthropic")meta.textContent += " · Anthropic";
      else if(providerFor(meta.textContent)==="local")meta.textContent += " · Local AI";
      if (message.reasoning_effort && message.reasoning_effort !== "default") meta.textContent += " · " + (effortLabels[message.reasoning_effort] || message.reasoning_effort);
      if (Number.isInteger(message.usage?.total_tokens)) {
        meta.textContent += " · " + number(message.usage.total_tokens) + " 토큰";
        if (message.usage?.estimated_usd > 0) meta.textContent += " · ~" + fmtUsd(message.usage.estimated_usd);
        meta.title = `입력 ${number(message.usage.input_tokens)} · 출력 ${number(message.usage.output_tokens)}`;
      }
    }
    const content = article.querySelector(".message-content");
    article.querySelector(".message-annotations")?.remove();
    article.querySelector(".message-mentions")?.remove();
    article.querySelector(".message-attachments")?.remove();
    if (message.role === "user") {
      if (message.annotations?.length && window.GPTAnnotations) {
        content.before(window.GPTAnnotations.renderSentCards(message.annotations));
      }
      if (message.mentions?.length && window.GPTMentions) {
        content.before(window.GPTMentions.renderSentChips(message.mentions));
      }
      if (message.attachments?.length) {
        const list = document.createElement("div");
        list.className = "message-attachments";
        for (const att of message.attachments) list.append(makeAttachmentChip(att, { removable: false }));
        content.before(list);
      }
      renderPlainTextWithLinks(content, message.content || "");
      content.hidden = !message.content && (!!message.attachments?.length || !!message.annotations?.length || !!message.mentions?.length);
    } else if (!message.content && message.status === "pending") {
      const dots = document.createElement("div"); dots.className = "thinking";
      dots.setAttribute("aria-label", "답변 생성 중");
      dots.append(document.createElement("span"), document.createElement("span"), document.createElement("span"));
      content.replaceChildren(dots);
    } else markdown(content, message.content, message.status !== "pending",{chatId:article.dataset.chatId,messageId:message.id});
    article.querySelector(".message-status")?.remove();
    article.querySelector(".memory-sources")?.remove();
    if (message.sources?.length) {
      const sources = document.createElement("details"); sources.className = "memory-sources";
      const summary = document.createElement("summary"); summary.textContent = `참고 대화 ${message.sources.length}`;
      sources.append(summary);
      message.sources.forEach((source, index) => {
        const row = document.createElement("div"); row.className = "memory-source";
        row.append(actionButton(`[기억${index + 1}] ${source.title} · ${source.role === "user" ? "사용자" : "모델 답변"}`, () => openSource(source)));
        const quote = document.createElement("p"); quote.textContent = source.excerpt;
        row.append(quote); sources.append(row);
      });
      article.append(sources);
    }
    if (["failed", "interrupted"].includes(message.status) || message.note) {
      const note = document.createElement("p"); note.className = "message-status";
      note.classList.toggle("is-paused",message.status==="interrupted");
      note.textContent = message.note || "응답이 중단되었습니다. 미완성 응답은 다음 질문의 문맥에서 제외됩니다.";
      article.append(note);
    }
  }
  function renderConversation() {
    window.GPTAgent?.selectChat(activeId);
    const chat = current();
    window.GPTAnnotations?.setActiveChat(activeId, chat);
    window.GPTMentions?.setActiveChat(activeId);
    window.GPTRewind?.setActiveChat(activeId);
    $("prompt").value = drafts.get(activeId || "new") || "";
    $("error-banner").hidden = !chatErrors.has(activeId);
    if (chatErrors.has(activeId)) $("error-text").textContent = chatErrors.get(activeId);
    const hasMessages = !!chat?.messages.length;
    document.querySelector(".main").classList.toggle("is-empty", !hasMessages);
    $("welcome").hidden = hasMessages;
    $("starter-actions").hidden = hasMessages;
    $("messages").hidden = !hasMessages;
    $("messages").replaceChildren();
    $("chat-memory-controls").hidden = !hasMessages;
    $("chat-memory-controls").open = false;
    $("chat-concepts").value = (chat?.concepts || []).join(", ");
    $("chat-shared").checked = chat?.shared !== false;
    if(chat?.message_offset){
      const controls=document.createElement('div');controls.className='history-controls';
      const start=chat.historyOffset??chat.message_offset;
      if(start>0){const previous=actionButton('이전 기록',()=>loadHistory(chat,Math.max(0,start-40)));previous.dataset.action='older-history';controls.append(previous);}
      controls.append(document.createTextNode('보관 '+chat.message_offset.toLocaleString()+'개 메시지'));
      if(chat.historyMessages?.length&&chat.historyEnd<chat.message_offset)controls.append(actionButton('다음 기록',()=>loadHistory(chat,chat.historyEnd)));
      $("messages").append(controls);
      for(const message of chat.historyMessages||[])$("messages").append(makeMessage(message,chat));
      if(chat.historyMessages?.length){const divider=document.createElement('p');divider.className='history-divider';divider.textContent=chat.historyEnd<chat.message_offset?'⋯ 최근 대화':'최근 대화';$("messages").append(divider);}
    }
    if (chat) for (const message of chat.messages) $("messages").append(makeMessage(message, chat));
    document.title = hasMessages ? chat.title + " · GPT Local" : "GPT Local";
    renderComposerAttachments();
    updateModelLabels();
    renderSidebar(); updateControls();
    resizeInput();
    if (hasMessages) scrollBottom();
    else { $("scroll-area").scrollTop = 0; $("jump-bottom").hidden = true; }
    window.dispatchEvent(new CustomEvent("gpt-conversation-rendered",{detail:{chatId:activeId}}));
  }
  function updateModelLabels() {
    const model = current()?.model || defaultModel;
    $("model-badge").textContent = model;
    $("open-model-settings").title = `${model} · 모델·추론 수준 빠르게 변경`;
    $("effort-badge").textContent = effortLabels[currentEffort()] || currentEffort();
    $("effort-badge").hidden = currentEffort() === "default";
    window.GPTLocalLoader?.syncModel?.(model, { autoLoad: true });
  }
  function nearBottom() {
    const area = $("scroll-area");
    return area.scrollHeight - area.scrollTop - area.clientHeight < 130;
  }
  function scrollBottom() {
    $("scroll-area").scrollTop = $("scroll-area").scrollHeight;
    $("jump-bottom").hidden = true;
  }
  function resizeInput() {
    const input = $("prompt");
    input.style.height = "auto";
    input.style.height = Math.min(input.scrollHeight, 260) + "px";
    $("char-count").textContent = input.value.length > 1000 ? input.value.length.toLocaleString() + "자" : "";
    updateControls();
  }
  let draftRunMode = "act", draftSubagents = null, defaultSubagents = false;
  const pendingModes = new Map();
  const draftAttachments = new Map();
  function currentAttachments(id = activeId || "new") {
    return draftAttachments.get(id) || [];
  }
  function fmtAttachmentSize(bytes) {
    bytes = Number(bytes) || 0;
    if (bytes < 1024) return `${bytes} B`;
    if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(1)} KB`;
    return `${(bytes / (1024 * 1024)).toFixed(1)} MB`;
  }
  function attachmentBadge(att) {
    const ext = (att.name || "").split(".").length > 1 ? att.name.split(".").at(-1).toUpperCase().slice(0, 5) : "";
    if (ext) return ext;
    return { image: "IMG", document: "DOC", text: "TXT" }[att.kind] || "FILE";
  }
  let attachmentPreviewDialog = null;
  function ensureAttachmentPreviewDialog() {
    if (attachmentPreviewDialog) return attachmentPreviewDialog;
    const d = document.createElement("dialog");
    d.id = "attachment-preview-dialog";
    d.className = "attachment-preview-dialog";
    d.setAttribute("aria-labelledby", "att-preview-title");
    d.innerHTML = `
      <div class="attachment-preview-shell">
        <header class="attachment-preview-header">
          <div>
            <h2 id="att-preview-title">첨부 파일</h2>
            <small id="att-preview-meta"></small>
          </div>
          <div class="attachment-preview-actions">
            <a id="att-preview-download" class="secondary-button" download>다운로드</a>
            <button id="att-preview-close" class="icon-button" type="button" aria-label="미리보기 닫기">×</button>
          </div>
        </header>
        <div id="att-preview-body" class="attachment-preview-body"></div>
      </div>
    `;
    document.body.append(d);
    d.querySelector("#att-preview-close").onclick = () => d.close();
    attachmentPreviewDialog = d;
    return d;
  }
  async function openAttachmentPreview(att) {
    if (!att?.id) return;
    const d = ensureAttachmentPreviewDialog();
    const title = d.querySelector("#att-preview-title");
    const meta = d.querySelector("#att-preview-meta");
    const dl = d.querySelector("#att-preview-download");
    const body = d.querySelector("#att-preview-body");
    title.textContent = att.name || "첨부 파일";
    meta.textContent = `${attachmentBadge(att)} · ${fmtAttachmentSize(att.size)}`;
    dl.href = `/api/attachments/${encodeURIComponent(att.id)}`;
    dl.download = att.name || "file";
    body.replaceChildren();
    if (att.kind === "image") {
      const img = document.createElement("img");
      img.className = "attachment-preview-image";
      img.src = `/api/attachments/${encodeURIComponent(att.id)}`;
      img.alt = att.name || "첨부 이미지";
      body.append(img);
      d.showModal();
      return;
    }
    const loading = document.createElement("p");
    loading.className = "attachment-preview-note";
    loading.textContent = "불러오는 중…";
    body.append(loading);
    d.showModal();
    try {
      const data = await readJSON(`/api/attachments/${encodeURIComponent(att.id)}/preview`);
      body.replaceChildren();
      if (data.binary && !data.text) {
        const note = document.createElement("p");
        note.className = "attachment-preview-note";
        note.textContent = data.note || "미리보기를 지원하지 않는 파일입니다.";
        body.append(note);
      } else {
        const pre = document.createElement("pre");
        pre.className = "attachment-preview-code";
        pre.textContent = data.text || "(빈 파일)";
        body.append(pre);
        if (data.truncated) {
          const hint = document.createElement("p");
          hint.className = "attachment-preview-note";
          hint.textContent = "파일이 커서 앞부분만 표시합니다. 전체 내용은 다운로드로 확인하세요.";
          body.append(hint);
        }
      }
    } catch (err) {
      body.replaceChildren();
      const note = document.createElement("p");
      note.className = "attachment-preview-note is-error";
      note.textContent = err.message || "미리보기를 불러오지 못했습니다.";
      body.append(note);
    }
  }
  function makeAttachmentChip(att, { removable = false, onRemove = null } = {}) {
    const chip = document.createElement("div");
    chip.className = "attachment-chip" + (att.uploading ? " is-uploading" : "") + (att.kind === "image" ? " is-image" : "");
    const btn = document.createElement("button");
    btn.type = "button";
    btn.className = "attachment-chip-main";
    btn.title = att.name || "";
    btn.disabled = !!att.uploading || !att.id;
    if (att.kind === "image" && !att.uploading && att.id) {
      const thumb = document.createElement("img");
      thumb.className = "attachment-chip-thumb";
      thumb.src = `/api/attachments/${encodeURIComponent(att.id)}`;
      thumb.alt = "";
      btn.append(thumb);
    } else {
      const badge = document.createElement("span");
      badge.className = "attachment-chip-badge";
      badge.textContent = attachmentBadge(att);
      btn.append(badge);
    }
    const info = document.createElement("span");
    info.className = "attachment-chip-info";
    const nameEl = document.createElement("span");
    nameEl.className = "attachment-chip-name";
    nameEl.textContent = att.name || "파일";
    const metaEl = document.createElement("small");
    metaEl.className = "attachment-chip-size";
    metaEl.textContent = att.uploading ? "첨부 중…" : fmtAttachmentSize(att.size);
    info.append(nameEl, metaEl);
    btn.append(info);
    if (!att.uploading && att.id) btn.onclick = () => openAttachmentPreview(att);
    chip.append(btn);
    if (removable) {
      const del = document.createElement("button");
      del.type = "button";
      del.className = "attachment-chip-remove";
      del.setAttribute("aria-label", `${att.name || "파일"} 첨부 취소`);
      del.textContent = "×";
      del.onclick = () => onRemove?.();
      chip.append(del);
    }
    return chip;
  }
  function renderComposerAttachments() {
    const bar = $("composer-attachments");
    if (!bar) return;
    const key = activeId || "new";
    const list = currentAttachments(key);
    bar.replaceChildren();
    bar.hidden = !list.length;
    for (const item of list) {
      bar.append(makeAttachmentChip(item, {
        removable: true,
        onRemove: () => {
          const next = currentAttachments(key).filter(x => x.tempId !== item.tempId);
          if (item.localUrl) URL.revokeObjectURL(item.localUrl);
          if (item.id) api(`/api/attachments/${encodeURIComponent(item.id)}/delete`, {}).catch(() => {});
          if (next.length) draftAttachments.set(key, next);
          else draftAttachments.delete(key);
          renderComposerAttachments();
          updateControls();
        },
      }));
    }
  }
  function updateControls() {
    const busy = isBusy();
    const archived=!!current()?.archived;
    const localBlocked = !!window.GPTLocalLoader?.isBlocked?.();
    const livePersistent = window.GPTPersistent?.activeRunForChat?.(activeId) || null;
    const canLiveChat = !!livePersistent && !archived && startupReady && !localBlocked;
    const staged = currentAttachments();
    const hasUploading = staged.some(item => item.uploading);
    const hasActionableAnn = !!window.GPTAnnotations?.hasActionableDraft?.(activeId);
    const hasMentions = !busy && !!(window.GPTMentions?.getDraft?.(activeId)?.length);
    const hasInput = !!$("prompt").value.trim() || hasActionableAnn || hasMentions || (!busy && staged.some(item => !item.uploading && item.id));
    $("send").disabled = (busy && !canLiveChat) || archived || !startupReady || localBlocked || hasUploading || !hasInput;
    $("prompt").disabled = localBlocked;
    $("prompt").readOnly = archived;
    $("prompt").placeholder = localBlocked
      ? (window.GPTLocalLoader.blockPlaceholder?.() || "로컬 모델 로딩 중… 준비되면 입력창이 활성화됩니다.")
      : (canLiveChat
        ? "실행 중 질문이나 지시 입력… (Enter 다음 스텝 반영 · Tab 완료 후 대기열)"
        : "메시지 또는 코드");
    $("composer").classList.toggle("is-model-locked", localBlocked);
    $("send").hidden = busy && !canLiveChat;
    $("send").title = localBlocked ? "로컬 모델 준비 대기 중" : (canLiveChat ? "다음 스텝에 반영 (Steer)" : "전송");
    $("stop").hidden = !busy;
    $("stop").disabled = !runs.has(activeId) && !(window.GPTAgent?.enabled && remoteActive.has(activeId));
    window.GPTPersistent?.syncLiveDock?.(activeId, livePersistent, canLiveChat);
    const mode = pendingModes.get(activeId) || current()?.run_mode || draftRunMode;
    if ($("run-mode").value !== mode) {
      $("run-mode").value = mode;
      $("run-mode").dispatchEvent(new Event("input"));
    }
    $("run-mode").disabled = busy || archived || localBlocked;
    $("use-subagents").disabled = busy || archived || localBlocked;
    $("use-subagents").checked = (current() ? current().subagents : draftSubagents) ?? defaultSubagents;
    if ($("use-persistent")) $("use-persistent").disabled = busy || archived || localBlocked;
    $("new-chat").disabled = false;
    $("settings").disabled = false;
    $("open-model-settings").disabled = false;
    if ($("connection")) $("connection").disabled = false;
    $("attach").disabled = busy || archived || localBlocked;
    for (const btn of document.querySelectorAll("#starter-actions .suggestion")) {
      btn.disabled = busy || archived || localBlocked;
    }
    $("clear-history").disabled = anyBusy();
    $("clear-history-help").hidden = !$("clear-history").disabled;
    $("export").disabled = !current()?.messages.length;
    $("save-chat-memory").disabled = busy || archived || !vaultReady;
    $("knowledge").disabled = !vaultReady;
    if ($("settings-dialog")?.open) syncSettingsBusyLock();
  }
  let lastEnterSubmitAt = 0;
  function clearStrayNewline(chatKey) {
    requestAnimationFrame(() => {
      if ((activeId || "new") === chatKey && $("prompt").value === "\n") {
        $("prompt").value = "";
        drafts.set(chatKey, "");
        resizeInput();
      }
    });
  }
  async function sendMessage(modeOverride, options = {}) {
    const explicit = typeof options.text === "string";
    const explicitAnns = Array.isArray(options.annotations);
    const question = (explicit ? options.text : $("prompt").value).trim();
    const draftKey = activeId || "new";
    if (!explicit && question) {
      const handled = window.GPTContextMeter?.handleSlashCommand?.(question)
        || window.GPTRewind?.handleSlashCommand?.(question)
        || window.GPTAutomations?.handleSlashCommand?.(question);
      if (handled) {
        drafts.set(draftKey, "");
        $("prompt").value = "";
        resizeInput();
        clearStrayNewline(draftKey);
        return;
      }
    }
    const staged = explicit ? [] : currentAttachments(draftKey);
    if (staged.some(item => item.uploading)) return;
    const readyAttachments = staged.filter(item => item.id).map(({ id, name, size, mime, kind }) => ({ id, name, size, mime, kind }));
    const readyMentions = explicit ? [] : (window.GPTMentions?.getDraft?.(draftKey) || []);
    const readyAnnotations = explicitAnns
      ? options.annotations
      : (explicit ? [] : (window.GPTAnnotations?.getDraft?.(draftKey) || []));
    const hasActionableAnn = readyAnnotations.some(a => a.kind === "comment" && !!(a.comment || "").trim());
    if (current()?.archived || !startupReady || (!question && !hasActionableAnn && !readyMentions.length && (!readyAttachments.length || isBusy()))) {
      if (!explicit && !$("prompt").value.trim() && $("prompt").value) {
        $("prompt").value = "";
        drafts.set(draftKey, "");
        resizeInput();
      }
      return;
    }
    if (isBusy()) {
      if (window.GPTPersistent?.activeRunForChat?.(activeId)) {
        const targetChatId = activeId;
        const livePayload = readyAnnotations.length && window.GPTAnnotations
          ? window.GPTAnnotations.formatForLiveText(question, readyAnnotations)
          : question;
        if (!explicit) {
          drafts.set(targetChatId, "");
          $("prompt").value = "";
          resizeInput();
          clearStrayNewline(targetChatId);
        }
        if (!explicitAnns && readyAnnotations.length) window.GPTAnnotations?.consumeDraft(targetChatId);
        try {
          await window.GPTPersistent.sendLiveMessage(targetChatId, livePayload, { interruptNow: !!options.interruptNow });
          if (activeId === targetChatId) scrollBottom();
        } catch (error) {
          if (!explicit) {
            drafts.set(targetChatId, question);
            if (activeId === targetChatId) { $("prompt").value = question; resizeInput(); }
          }
          if (!explicitAnns && readyAnnotations.length) window.GPTAnnotations?.restoreDraft(targetChatId, readyAnnotations);
          showError(error.message || "메시지를 전달하지 못했습니다.");
        }
      }
      return;
    }
    if (!readyFor(current()?.model||defaultModel)) { openSettings("keys"); return; }
    if (window.GPTLocalLoader?.isBlocked?.()) {
      showError(window.GPTLocalLoader.blockPlaceholder?.() || "로컬 모델이 준비될 때까지 기다려 주세요.");
      return;
    }
    await window.GPTProjects?.ready;
    if(isBusy()||!vaultReady)return;
    let chat = current();
    if (!chat) {
      const firstAnnText = readyAnnotations[0]?.comment || readyAnnotations[0]?.quote || "";
      const firstMention = readyMentions[0]?.label || "";
      const titleBase = question ? question.replace(/\s+/g, " ") : (firstAnnText ? firstAnnText.replace(/\s+/g, " ") : (firstMention || readyAttachments[0]?.name || "첨부 파일"));
      chat = { id: crypto.randomUUID(), title: titleBase.slice(0, 38), messages: [], revision:0, shared:true, concepts:[], model:defaultModel, reasoning_effort:reasoningByModel[defaultModel] || "default", run_mode:draftRunMode };
      if (draftSubagents !== null) chat.subagents = draftSubagents;
      draftSubagents = null;
      window.GPTProjects?.adoptChat(chat.id);
      chats.unshift(chat); activeId = chat.id; drafts.delete("new");
    }
    preparations.add(chat.id); updateControls(); renderSidebar();
    try { if (chat) await syncChat(chat); }
    catch (error) { chatError(chat, error.message); return; }
    finally { preparations.delete(chat.id); updateControls(); renderSidebar(); }
    if (modeOverride === "act") chat.run_mode = modeOverride;
    const userMsg = { id: crypto.randomUUID(), role: "user", content: question, status: "complete", note: "" };
    if (readyAttachments.length) userMsg.attachments = readyAttachments;
    if (readyAnnotations.length) userMsg.annotations = readyAnnotations;
    if (readyMentions.length) userMsg.mentions = readyMentions;
    chat.messages.push(userMsg);
    if (!explicit && readyMentions.length) {
      window.GPTMentions?.consumeDraft(draftKey);
      if (chat.id !== draftKey) window.GPTMentions?.consumeDraft(chat.id);
    }
    if (!explicitAnns && readyAnnotations.length) {
      window.GPTAnnotations?.consumeDraft(draftKey);
      if (chat.id !== draftKey) window.GPTAnnotations?.consumeDraft(chat.id);
    }
    if (!explicit) {
      for (const item of staged) if (item.localUrl) URL.revokeObjectURL(item.localUrl);
      draftAttachments.delete(draftKey);
      draftAttachments.delete(chat.id);
      drafts.set(chat.id, "");
      if (activeId === chat.id) { $("prompt").value = ""; renderComposerAttachments(); resizeInput(); clearStrayNewline(chat.id); }
    }
    await generate(chat);
  }
  async function generate(chat) {
    if (isBusy(chat)) return;
    const job = {controller:new AbortController(), stream:prefs.stream, useKnowledge:prefs.useKnowledge};
    runs.set(chat.id, job); chatErrors.delete(chat.id); unread.delete(chat.id);
    const answer = { id: crypto.randomUUID(), role: "assistant", content: "", status: "pending", note: "", sources:[], model:chat.model || defaultModel, reasoning_effort:chat.reasoning_effort || "default", usage:{} };
    chat.messages.push(answer);
    persist();
    if (activeId === chat.id) { rememberDraft(); renderConversation(); }
    else { renderSidebar(); updateControls(); }
    let lastRender = 0, completed = false, saved = false, paused = false;
    const refresh = (force = false) => {
      if (activeId !== chat.id) return;
      if (!force && performance.now() - lastRender < 90) return;
      lastRender = performance.now();
      const follow = nearBottom();
      const article = [...$("messages").children].find(item => item.dataset.messageId === answer.id);
      if (!article) return;
      updateMessageContent(article, answer);
      if (follow) scrollBottom();
    };
    try {
      await saveChat(chat);
      saved = true;
      if (job.controller.signal.aborted) throw new DOMException("Aborted", "AbortError");
      const payload = {chat_id:chat.id, answer_id:answer.id, revision:chat.revision,
          stream: job.stream, use_knowledge:job.useKnowledge};
      const persistentPayload = window.GPTPersistent?.payloadForSubmit?.();
      if (persistentPayload) payload.persistent = persistentPayload;
      await window.GPTLinkedFolder?.ensureReady?.().catch(() => {});
      const useAgent = window.GPTAgent && await window.GPTAgent.ready;
      if (!useAgent && chat.run_mode === "plan") throw new Error("계획 모드를 사용하려면 에이전트 연결을 확인하세요.");
      const response = useAgent ? await window.GPTAgent.submit(payload, job) : await fetch("/api/chat", {
        method: "POST", signal: job.controller.signal,
        headers: { "Content-Type": "application/json", "X-GPT-Request": "1" },
        body: JSON.stringify(payload),
      });
      if (!response.ok) {
        const data = await response.json();
        throw new Error(data.error || `서버 오류 (HTTP ${response.status})`);
      }
      const reader = response.body.getReader();
      const decoder = new TextDecoder();
      let buffer = "";
      function consume(line) {
        if (!line.trim()) return;
        const item = JSON.parse(line);
        if (item.type === "delta") {
          answer.content += item.content;
          refresh();
        } else if (item.type === "reset" || item.type === "replace") {
          answer.content = item.content || "";
          refresh(true);
        } else if (item.type === "memory") {
          answer.sources = item.sources || [];
          refresh(true);
        } else if (item.type === "model") {
          answer.model = item.model; answer.reasoning_effort = item.reasoning_effort || answer.reasoning_effort; refresh(true);
        } else if (item.type === "error") throw new Error(item.error);
        else if (item.type === "done") {
          completed = true;
          if (item.revision) chat.revision = item.revision;
          if (item.model) answer.model = item.model;
          answer.usage = item.usage || {};
          if(item.finish_reason==="paused"){paused=true;answer.note=item.note||"설정한 작업 한도에서 일시 정지했습니다.";}
          if (item.warning) chatError(chat, item.warning);
          if (item.finish_reason === "length") answer.note = "응답 길이 제한에 도달했습니다. 이어서 작성해 달라고 요청하세요.";
          if (item.finish_reason === "content_filter") answer.note = "모델의 콘텐츠 필터에 의해 일부 응답이 제한되었습니다.";
        }
      }
      try {
        while (true) {
          const { done, value } = await reader.read();
          if (done) break;
          buffer += decoder.decode(value, { stream: true });
          let index;
          while ((index = buffer.indexOf("\n")) !== -1) {
            const line = buffer.slice(0, index); buffer = buffer.slice(index + 1); consume(line);
          }
        }
        buffer += decoder.decode();
        if (buffer.trim()) consume(buffer);
      } finally {
        await reader.cancel().catch(() => {});
        reader.releaseLock();
      }
      if (!completed) throw new Error("연결이 끊겨 응답을 완성하지 못했습니다.");
      answer.status = paused ? "interrupted" : "complete";
    } catch (err) {
      if (err.name === "AbortError") {
        answer.status = "interrupted";
        answer.note = "응답 표시를 중단했습니다. 미완성 응답은 다음 질문의 문맥에서 제외됩니다.";
        toast("중단 요청을 보냈습니다. 공급자 측 생성은 잠시 계속될 수 있습니다.");
      } else {
        answer.status = "failed";
        answer.note = "응답을 완성하지 못했습니다. 다시 생성할 수 있습니다.";
        chatError(chat, err.message || "요청에 실패했습니다.");
      }
    } finally {
      if (saved) {
        try {
          const data = await readJSON("/api/chats/get?id=" + encodeURIComponent(chat.id));
          chat.revision = data.chat.revision;
          const stored = data.chat.messages.find(message => message.id === answer.id);
          if (!data.generating && stored && stored.status !== "pending") Object.assign(answer, stored);
          if(!data.generating){chat.messages=data.chat.messages;chat.history=data.chat.history;chat.message_offset=data.chat.message_offset||0;delete chat.historyMessages;delete chat.historyOffset;delete chat.historyEnd;}
          if (data.generating) remoteActive.add(chat.id); else remoteActive.delete(chat.id);
        } catch (error) { chatError(chat, "응답의 로컬 저장 상태를 확인하지 못했습니다. " + error.message); }
      }
      runs.delete(chat.id);
      if (activeId !== chat.id) unread.add(chat.id);
      refresh(true); persist(); renderSidebar(); updateControls();
      if (activeId === chat.id) {
        renderConversation();
        const article = [...$("messages").children].find(item => item.dataset.messageId === answer.id);
        article?.querySelectorAll(".message-actions button").forEach(button => { button.disabled = isBusy(chat); });
        if (completed && !paused && !isBusy(chat)) {
          const nextQueued = window.GPTPersistent?.shiftFollowUp?.(chat.id);
          if (nextQueued) {
            setTimeout(() => {
              if (activeId === chat.id && !isBusy(chat)) {
                sendMessage(undefined, { text: nextQueued });
              }
            }, 120);
          }
        }
      }
      loadLocalUsage().catch(() => { $("usage-badge").textContent = "확인 필요"; });
    }
  }
  async function attachFiles(files) {
    if (isBusy() || current()?.archived || !files?.length) return;
    const draftId = activeId || "new";
    const incoming = [...files];
    const existing = currentAttachments(draftId);
    if (existing.length + incoming.length > 10) {
      showError("한 메시지에 최대 10개의 파일까지 첨부할 수 있습니다.");
      $("file-input").value = "";
      return;
    }
    for (const file of incoming) {
      if (file.size > 4_000_000) {
        showError(`${file.name}: 파일당 첨부 한도는 4 MB입니다.`);
        continue;
      }
      const isImage = (file.type || "").startsWith("image/") || /\.(?:png|jpe?g|webp|gif)$/i.test(file.name);
      const entry = {
        tempId: crypto.randomUUID(),
        uploading: true,
        id: null,
        name: file.name,
        size: file.size,
        mime: file.type || "application/octet-stream",
        kind: isImage ? "image" : "text",
        localUrl: null,
      };
      draftAttachments.set(draftId, [...currentAttachments(draftId), entry]);
      if ((activeId || "new") === draftId) { renderComposerAttachments(); updateControls(); }
      try {
        const dataUrl = await new Promise((resolve, reject) => {
          const reader = new FileReader();
          reader.onload = () => resolve(String(reader.result || ""));
          reader.onerror = () => reject(new Error("파일을 읽지 못했습니다."));
          reader.readAsDataURL(file);
        });
        const base64 = dataUrl.includes(",") ? dataUrl.split(",", 2)[1] : "";
        const res = await api("/api/attachments", { name: file.name, mime: file.type || "", data: base64 });
        const saved = res?.attachment;
        if (!saved?.id) throw new Error("첨부 파일을 저장하지 못했습니다.");
        Object.assign(entry, saved, { uploading: false });
      } catch (err) {
        const next = currentAttachments(draftId).filter(x => x.tempId !== entry.tempId);
        if (entry.localUrl) URL.revokeObjectURL(entry.localUrl);
        if (next.length) draftAttachments.set(draftId, next);
        else draftAttachments.delete(draftId);
        showError(`${file.name}: ${err.message || "첨부에 실패했습니다."}`);
      }
      if ((activeId || "new") === draftId) { renderComposerAttachments(); updateControls(); }
    }
    $("file-input").value = "";
    if ((activeId || "new") === draftId) $("prompt").focus();
  }
  function exportChat() {
    const chat = current();
    if (!chat?.messages.length) return;
    if(chat.revision&&!chat.unsaved){const a=document.createElement('a');a.href='/api/chats/export?id='+encodeURIComponent(chat.id);a.download='gpt-local.md';a.click();return;}
    const text = `# ${chat.title}\n\n모델: ${chat.model || defaultModel}\n\n` + chat.messages.map(m =>
      `## ${m.role === "user" ? "나" : "ChatGPT · " + (m.model || chat.model || defaultModel)}\n\n${m.content}${m.status !== "complete" ? "\n\n> 미완성 응답" : ""}\n`).join("\n---\n\n");
    const url = URL.createObjectURL(new Blob([text], { type: "text/markdown;charset=utf-8" }));
    const a = document.createElement("a");
    a.href = url; a.download = "gpt-local-" + new Date().toISOString().slice(0, 10) + ".md";
    a.click(); setTimeout(() => URL.revokeObjectURL(url), 1000);
  }

  async function openSource(source) {
    try {
      const data = await readJSON("/api/chats/get?id=" + encodeURIComponent(source.chat_id)+(source.message_id?'&message_id='+encodeURIComponent(source.message_id):''));
      const old = chats.findIndex(chat => chat.id === source.chat_id);
      if (old < 0) chats.unshift(data.chat); else if (!runs.has(source.chat_id) && !preparations.has(source.chat_id)) Object.assign(chats[old], data.chat);
      if (data.generating) remoteActive.add(source.chat_id);
      const selected=chats.find(c=>c.id===source.chat_id);
      if(data.history_page&&selected){selected.historyMessages=data.history_page.messages.filter(m=>!selected.messages.some(n=>n.id===m.id));selected.historyOffset=data.history_page.offset;selected.historyEnd=data.history_page.offset+data.history_page.messages.length;}
      $("knowledge-dialog").close(); selectChat(source.chat_id);
      const article = [...$("messages").children].find(element => element.dataset.messageId === source.message_id);
      if(article){
        for(const old of $("messages").querySelectorAll('.source-focus'))old.classList.remove('source-focus');
        article.classList.add('source-focus');article.tabIndex=-1;article.focus({preventScroll:true});article.scrollIntoView({block:"center"});
      }
    } catch (error) { toast("출처 대화를 열지 못했습니다. " + error.message); }
  }
  async function loadHistory(chat,offset){
    try{
      const data=await readJSON('/api/chats/history?id='+encodeURIComponent(chat.id)+'&offset='+offset+'&limit=40');
      chat.historyMessages=data.messages.filter(m=>!chat.messages.some(n=>n.id===m.id));chat.historyOffset=data.offset;chat.historyEnd=data.offset+data.messages.length;
      if(activeId===chat.id){renderConversation();$('scroll-area').scrollTop=0;}
    }catch(error){chatError(chat,error.message);}
  }
  function knowledgeError(error) {
    $("knowledge-error").textContent = error.message;
    $("knowledge-error").hidden = false;
  }
  function drawKnowledge(graph) {
    $("knowledge-stats").replaceChildren();
    for (const [label, value] of [["대화",graph.chat_count],["공유",graph.shared_count],["개념",graph.nodes.length],["함께 등장",graph.relations.length]]) {
      const stat = document.createElement("div"); stat.className = "knowledge-stat";
      const number = document.createElement("strong"); number.textContent = String(value);
      const caption = document.createElement("span"); caption.textContent = label;
      stat.append(number, caption); $("knowledge-stats").append(stat);
    }
    $("vault-folder").textContent = graph.folder;
    $("concept-definitions").value = graph.definitions.map(node => node.label + (node.aliases.length ? " = " + node.aliases.join(", ") : "")).join("\n");
    $("concept-graph").replaceChildren();
    if (!graph.nodes.length) {
      const empty = document.createElement("p"); empty.className = "empty-knowledge";
      empty.textContent = "개념 없음";
      $("concept-graph").append(empty);
      document.querySelector(".alias-editor").open = true;
    }
    for (const node of graph.nodes) {
      const card = document.createElement("div"); card.className = "concept-card";
      const title = document.createElement("strong"); title.textContent = node.label;
      card.append(title);
      if (node.aliases.length) {
        const aliases = document.createElement("small"); aliases.textContent = node.aliases.join(" · "); card.append(aliases);
      }
      const links = graph.mentions.filter(edge => edge.concept_id === node.id);
      for (const link of links) {
        const chat = graph.chats.find(item => item.id === link.chat_id);
        if (chat) card.append(actionButton("↳ " + chat.title, () => openSource({chat_id:chat.id})));
      }
      const related = graph.relations.filter(edge => edge.from === node.id || edge.to === node.id)
        .map(edge => graph.nodes.find(other => other.id === (edge.from === node.id ? edge.to : edge.from))?.label).filter(Boolean);
      if (related.length) {
        const relations = document.createElement("div"); relations.className = "related-concepts";
        relations.setAttribute("role", "group"); relations.setAttribute("aria-label", "함께 등장한 개념");
        for (const label of related) {
          const chip = actionButton(label, () => {
            $("knowledge-query").value = label;
            $("knowledge-search").requestSubmit();
          });
          chip.title = label + " 검색";
          relations.append(chip);
        }
        card.append(relations);
      }
      $("concept-graph").append(card);
    }
  }
  async function openKnowledge() {
    closeSidebar();
    $("knowledge-error").hidden = true;
    $("knowledge-results").replaceChildren();
    $("restore-recovery").hidden = !localStorage.getItem(RECOVERY_KEY);
    $("knowledge-dialog").showModal();
    try { drawKnowledge(await readJSON("/api/knowledge")); }
    catch (error) { knowledgeError(error); }
  }

  $("knowledge").addEventListener("click", () => window.PersonalMemory.open());
  window.addEventListener('gpt-open-vault',openKnowledge);
  $("close-knowledge").addEventListener("click", () => $("knowledge-dialog").close());
  $("reload-vault").addEventListener("click", async () => {
    await loadVault();
    try { drawKnowledge(await readJSON("/api/knowledge")); } catch (error) { knowledgeError(error); }
  });
  $("restore-recovery").addEventListener("click", async () => {
    try {
      const chat = JSON.parse(localStorage.getItem(RECOVERY_KEY) || "null");
      if (!chat) throw new Error("복원할 임시본이 없습니다.");
      const restored = {...chat, id:crypto.randomUUID(), revision:0, title:chat.title.slice(0, 180) + " (임시본 복원)"};
      for (const message of restored.messages) if (message.status === "pending") message.status = "interrupted";
      await saveChat(restored);
      localStorage.removeItem(RECOVERY_KEY);
      await loadVault(); activeId = restored.id; persist(); renderConversation();
      $("knowledge-dialog").close(); toast("임시본 복원됨");
    } catch (error) { knowledgeError(error); }
  });
  $("knowledge-search").addEventListener("submit", async event => {
    event.preventDefault(); $("knowledge-error").hidden = true;
    try {
      const data = await api("/api/knowledge/search", {query:$("knowledge-query").value});
      $("knowledge-results").replaceChildren();
      for (const source of data.sources) {
        const item = document.createElement("div"); item.className = "knowledge-result";
        item.append(actionButton(source.title + " · " + (source.role === "user" ? "사용자" : "모델 답변"), () => openSource(source)));
        const quote = document.createElement("p"); quote.textContent = source.excerpt;
        item.append(quote); $("knowledge-results").append(item);
      }
      if (!data.sources.length) $("knowledge-results").textContent = "검색 결과 없음";
    } catch (error) { knowledgeError(error); }
  });
  $("save-definitions").addEventListener("click", async () => {
    $("knowledge-error").hidden = true;
    try {
      const concepts = $("concept-definitions").value.split("\n").map(line => line.trim()).filter(Boolean).map(line => {
        const index = line.indexOf("=");
        return {label:(index < 0 ? line : line.slice(0, index)).trim(),
          aliases:index < 0 ? [] : line.slice(index + 1).split(",").map(alias => alias.trim()).filter(Boolean)};
      });
      drawKnowledge(await api("/api/knowledge/concepts", {concepts}));
      toast("저장됨");
    } catch (error) { knowledgeError(error); }
  });
  $("save-chat-memory").addEventListener("click", async () => {
    const chat = current();
    if (isBusy(chat) || !chat) return;
    const concepts = $("chat-concepts").value.split(",").map(label => label.trim()).filter(Boolean);
    const proposed = {...chat, concepts, shared:$("chat-shared").checked};
    try {
      await saveChat(proposed); Object.assign(chat, proposed);
      $("chat-memory-controls").open = false;
      toast("저장됨");
    } catch (error) { showError(error.message); }
  });

  $("new-chat").addEventListener("click", () => { window.GPTProjects?.clearSelection?.(); newChat(); });
  window.addEventListener('gpt-project-navigate',newChat);
  window.addEventListener('gpt-project-new-chat',newChat);
  window.addEventListener('gpt-projects-changed',()=>{rememberDraft();window.GPTProjects?.selectForChat(activeId);renderConversation();});
  window.addEventListener('gpt-chat-actions-ready',renderSidebar);
  window.addEventListener('gpt-chat-action-error',event=>showError(event.detail));
  window.addEventListener('gpt-chat-delete-request',event=>deleteChat(event.detail.chat_id));
  window.addEventListener('gpt-chat-preferences',async event=>{
    const pref=event.detail.preferences,chat=chats.find(c=>c.id===pref.id);if(chat)Object.assign(chat,pref);
    if(!chat&&!pref.archived){await loadVault();return;}
    if(Object.hasOwn(event.detail.changes,'archived')){
      if(pref.archived&&activeId===pref.id){rememberDraft();activeId=null;}
      persist();renderConversation();
    }else{renderSidebar();updateControls();if(activeId===pref.id)document.title=pref.title+' · GPT Local';}
  });
  $("composer").addEventListener("submit", event => { event.preventDefault(); sendMessage(); });
  $("prompt").addEventListener("beforeinput", event => {
    if ((event.inputType === "insertLineBreak" || event.data === "\n") && performance.now() - lastEnterSubmitAt < 250) {
      event.preventDefault();
    }
  });
  $("prompt").addEventListener("input", () => {
    if ($("prompt").value === "\n" && performance.now() - lastEnterSubmitAt < 250) {
      $("prompt").value = "";
    }
    rememberDraft();
    resizeInput();
  });
  $("prompt").addEventListener("keydown", event => {
    if (event.isComposing || event.keyCode === 229) return;
    if (event.key === "Enter" && !event.shiftKey) {
      lastEnterSubmitAt = performance.now();
      event.preventDefault();
      sendMessage(undefined, { interruptNow: event.ctrlKey || event.metaKey });
    }
    if (event.key === "Tab") {
      const input = $("prompt");
      const queuedAnns = window.GPTAnnotations?.getDraft?.(activeId) || [];
      const hasActionable = queuedAnns.some(a => a.kind === "comment" && !!(a.comment || "").trim());
      if (!event.shiftKey && isBusy() && window.GPTPersistent?.activeRunForChat?.(activeId) && (input.value.trim() || hasActionable)) {
        event.preventDefault();
        const rawText = input.value.trim();
        const payloadText = queuedAnns.length && window.GPTAnnotations
          ? window.GPTAnnotations.formatForLiveText(rawText, queuedAnns)
          : rawText;
        if (queuedAnns.length) window.GPTAnnotations?.consumeDraft(activeId);
        window.GPTPersistent.enqueueFollowUp(activeId, payloadText);
        drafts.set(activeId, "");
        input.value = "";
        resizeInput();
        return;
      }
      event.preventDefault();
      input.setRangeText("    ", input.selectionStart, input.selectionEnd, "end"); resizeInput();
    }
  });
  document.addEventListener("keydown", event => {
    if ((event.ctrlKey || event.metaKey) && event.key.toLowerCase() === "k" && !document.querySelector("dialog[open]")) {
      event.preventDefault(); window.GPTProjects?.clearSelection?.(); newChat();
    }
  });
  $("stop").addEventListener("click", async () => {
    const chatId = activeId;
    if (window.GPTAgent?.enabled) {
      try { await window.GPTAgent.cancelChat(chatId); }
      catch (error) { showError(error.message); }
    }
    runs.get(chatId)?.controller.abort();
  });
  window.addEventListener("gpt-persistent-ui-sync", updateControls);
  window.addEventListener("gpt-agent-event", event => {
    const {run, event:item} = event.detail;
    if (runs.has(run.chat_id)) return;
    const chat = chats.find(value => value.id === run.chat_id);
    const answer = chat?.messages.find(value => value.id === run.answer_id);
    if (!answer) return;
    if (run.persistent && item.type !== "settled") return;
    if (item.type === "round.start") answer.content = "";
    if (item.type === "text.delta") answer.content += item.data.text;
    if (item.type === "settled") {
      const result = item.data;
      answer.content = result.content;
      answer.status = result.status === "completed" ? "complete" : "interrupted";
      answer.note = result.note;
      answer.usage = result.usage;
      remoteActive.delete(run.chat_id);
      if (run.chat_id !== activeId) unread.add(run.chat_id);
    }
    if (run.chat_id === activeId && ["text.delta","round.start","settled"].includes(item.type)) renderConversation();
  });
  let subagentDefaultRequest=0;
  async function updateWorkerDefault() {
    const request=++subagentDefaultRequest;
    const id=window.GPTProjects?.projectForChat(activeId);
    try{
      const value=await window.GPTAgent.api("/api/workers/settings"+(id?"?project_id="+encodeURIComponent(id):""));
      if(request===subagentDefaultRequest){defaultSubagents=value.effective.enabled;updateControls();}
    }catch{}
  }
  window.addEventListener("gpt-agent-chat",updateWorkerDefault);
  window.addEventListener("gpt-projects-changed",updateWorkerDefault);
  window.addEventListener("gpt-worker-settings-saved",updateWorkerDefault);
  $("use-subagents").onchange = async event => {
    const value=event.target.checked, chat=current();
    if(!chat){draftSubagents=value;return;}
    preparations.add(chat.id);updateControls();
    try{
      await syncChat(chat);
      const saved=await saveChat({...chat,subagents:value});
      Object.assign(chat,saved||{}, {subagents:value});
    }catch(error){chatError(chat,error.message);}
    finally{preparations.delete(chat.id);updateControls();}
  };
  $("run-mode").onchange = async event => {
    const mode = event.target.value, chat = current();
    if (!chat) { draftRunMode = mode; return; }
    pendingModes.set(chat.id, mode);
    preparations.add(chat.id); updateControls();
    try {
      await syncChat(chat);
      await saveChat({...chat, run_mode:mode}).then(saved => {
        if (saved) Object.assign(chat, saved);
      });
      chat.run_mode = mode;
    } catch (error) { chatError(chat, error.message); }
    finally { pendingModes.delete(chat.id); preparations.delete(chat.id); updateControls(); }
  };
  $("plan-close").onclick = () => $("plan-dialog").close();
  $("plan-form").onsubmit = event => {
    event.preventDefault();
    const text = $("plan-text").value.trim();
    if (!text || isBusy()) return;
    $("plan-dialog").close();
    $("prompt").value = "검토한 다음 계획을 실행해 주세요.\n\n" + text;
    sendMessage("act");
  };
  $("settings").onclick = () => openSettings();
  $("open-model-settings").onclick = (event) => {
    event.stopPropagation();
    toggleQuickModelPopover();
  };
  $("quick-model-close")?.addEventListener("click", closeQuickModelPopover);
  $("quick-model-refresh")?.addEventListener("click", async () => {
    setQuickStatus("목록 새로고침 중…");
    await loadModels(true);
    setQuickStatus(modelError || "목록 갱신됨", !!modelError);
  });
  $("quick-model-search")?.addEventListener("input", renderQuickModelList);
  $("quick-model-full-settings")?.addEventListener("click", () => {
    closeQuickModelPopover();
    openSettings("model");
  });
  document.addEventListener("click", (event) => {
    const pop = $("quick-model-popover");
    if (pop && !pop.hidden && !event.target.closest?.(".quick-model-wrap")) {
      closeQuickModelPopover();
    }
  });
  document.addEventListener("keydown", (event) => {
    if (event.key === "Escape" && !$("quick-model-popover")?.hidden) {
      closeQuickModelPopover();
      $("open-model-settings")?.focus();
    }
  });
  if ($("connection")) $("connection").onclick = () => openSettings("keys");
  window.addEventListener("gpt-settings-open", ({detail}) => openSettings(detail.section, detail.integration));
  const openAIForm = $("openai-key-form");
  const openAIKeyDraft = settingsUI.track(openAIForm);
  $("settings-dialog").addEventListener("close", () => {
    $("api-key").type = "password";
    $("reveal-key").textContent = "보기";
    $("reveal-key").setAttribute("aria-pressed", "false");
  });
  $("reveal-key").onclick = () => {
    const visible = $("api-key").type === "password";
    $("api-key").type = visible ? "text" : "password";
    $("reveal-key").textContent = visible ? "숨김" : "보기";
    $("reveal-key").setAttribute("aria-pressed", String(visible));
  };
  openAIForm.onsubmit = async event => {
    event.preventDefault();
    $("save-openai-key").disabled = true;
    const status = $("openai-key-status");
    status.dataset.error = "false";
    try {
      if (await saveEnteredKey()) {
        openAIKeyDraft.saved();
        await loadModels(true);
        settingsUI.checked(status, $("saved-label"), true, "저장됨");
      }
    } catch (error) { status.textContent = error.message; status.dataset.error = "true"; }
    finally { $("save-openai-key").disabled = false; }
  };
  $("key-form").onsubmit = async event => {
    event.preventDefault();
    const model = $("model-manual").value.trim() || $("model-id").value;
    const limit = Number($("output-limit").value);
    if (await storeModel(model, settingsEfforts.get(model) || "default", limit)) modelDraft.reset();
  };
  $("delete-key").onclick = async () => {
    if (!await confirmAction("OpenAI 키 삭제", "이 서버에 저장한 OpenAI API 키를 삭제할까요?")) return;
    try {
      await api("/api/key/delete", {});
      openAIKeyDraft.reset();
      setKeyState(false);
      modelData = null; modelError = ""; ++modelTicket; drawModels();
    } catch (error) { $("openai-key-status").textContent = error.message; }
  };
  $("clear-history").addEventListener("click", async () => {
    if (anyBusy() || !vaultReady || !await confirmAction("모든 대화 삭제", "현재 목록의 모든 대화를 공유 검색에서 제외할까요? Markdown 원본은 data/trash에 보관합니다. 다른 브라우저에서도 목록에서 사라집니다.")) return;
    try {
      await api("/api/chats/archive", {chats:chats.map(chat => ({id:chat.id, revision:chat.revision}))});
      chats = []; activeId = null; persist(); renderConversation(); $("data-action-status").textContent = "휴지통으로 이동했습니다.";
    } catch (error) { $("data-action-status").textContent = error.message; }
  });
  function saveResponsePrefs() {
    prefs.stream = $("streaming").checked;
    prefs.useKnowledge = $("use-knowledge").checked;
    storePrefs();
    $("response-saved").textContent = "저장됨";
  }
  $("streaming").onchange = saveResponsePrefs;
  $("use-knowledge").onchange = saveResponsePrefs;
  $("show-thinking")?.addEventListener("change", async () => {
    const val = $("show-thinking").checked;
    $("response-saved").textContent = "저장 중…";
    try {
      await api("/api/settings", { show_thinking: val });
      $("response-saved").textContent = "저장됨";
    } catch (error) {
      $("show-thinking").checked = !val;
      $("response-saved").textContent = error.message || "저장 실패";
    }
  });
  $("chat-search")?.addEventListener("input", renderSidebar);
  $("chat-search-clear")?.addEventListener("click", () => {
    $("chat-search").value = "";
    renderSidebar();
    $("chat-search").focus();
  });
  function saveDisplay() {
    prefs.theme = $("settings-theme").value;
    prefs.fontSize = clampFontSize($("settings-font").value);
    applyTheme();
    storePrefs();
    resizeInput();
    $("display-saved").textContent = "저장됨";
  }
  $("settings-theme").onchange = saveDisplay;
  $("settings-font").onchange = saveDisplay;
  $("attach").addEventListener("click", () => $("file-input").click());
  $("file-input").addEventListener("change", () => attachFiles($("file-input").files));
  $("composer").addEventListener("dragover", event => {
    if (event.dataTransfer?.types?.includes("Files")) {
      event.preventDefault();
      $("composer").classList.add("is-dragover");
    }
  });
  $("composer").addEventListener("dragleave", event => {
    if (!$("composer").contains(event.relatedTarget)) $("composer").classList.remove("is-dragover");
  });
  $("composer").addEventListener("drop", event => {
    $("composer").classList.remove("is-dragover");
    if (event.dataTransfer?.files?.length) { event.preventDefault(); attachFiles(event.dataTransfer.files); }
  });
  $("prompt").addEventListener("paste", event => {
    const pastedFiles = [...(event.clipboardData?.files || [])];
    if (pastedFiles.length) {
      event.preventDefault();
      attachFiles(pastedFiles);
    }
  });
  $("export").addEventListener("click", exportChat);
  $("dismiss-error").addEventListener("click", () => { chatErrors.delete(activeId); $("error-banner").hidden = true; renderSidebar(); });
  $("menu").addEventListener("click", () => { $("sidebar").classList.add("open"); syncSidebar(); });
  $("sidebar-overlay").addEventListener("click", closeSidebar);
  $("jump-bottom").addEventListener("click", scrollBottom);
  $("scroll-area").addEventListener("scroll", () => { $("jump-bottom").hidden = nearBottom() || !current()?.messages.length; });
  document.querySelectorAll(".suggestion").forEach(button => button.addEventListener("click", () => {
    $("prompt").value = button.dataset.prompt; rememberDraft(); resizeInput(); $("prompt").focus();
  }));
  window.addEventListener("beforeunload", persist);
  window.addEventListener("resize", syncSidebar);
  window.GPTAnnotations?.configure({
    onChange: updateControls,
    onQuickSend: (directItems) => sendMessage(undefined, directItems ? { annotations: directItems, text: "" } : {}),
  });
  window.GPTMentions?.onChange(updateControls);
  window.GPTRewind?.onApplied((result) => {
    if (result?.chat) {
      const idx = chats.findIndex(c => c.id === result.chat.id);
      if (idx >= 0) Object.assign(chats[idx], result.chat);
      renderConversation();
    }
  });
  window.addEventListener("gpt-toast", (e) => { if (e.detail?.text) toast(e.detail.text); });
  initFontSizeControls(); syncSidebar(); loadState(); renderConversation(); resizeInput();
  Promise.all([loadVault(), status(), window.GPTProjects?.ready]).then(async ([, settingsReady, projectsReady]) => {
    startupReady = vaultReady && settingsReady && projectsReady !== false;
    const source = chatSource(location.pathname + location.search);
    if (source && vaultReady) await openSource(source);
    else renderConversation();
    document.documentElement.removeAttribute("data-loading");
    updateControls();
    document.querySelector(".source-focus")?.focus({preventScroll:true});
    if (startupReady && !configured && !claudeConfigured && !localConfigured) openSettings("keys");
  });
  loadLocalUsage().catch(() => { $("usage-badge").textContent = "확인 필요"; });
  setInterval(pollRemote, 1500);
})();
