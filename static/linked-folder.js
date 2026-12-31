/* Read-Only Linked Folder Bridge & UI:
 * - Connects an entire local folder (and all nested subfolders) via browser File System Access API
 *   with live read permission (ZERO file upload!)
 * - Streams on-demand list/glob/search/read requests from the agent over a lightweight SSE -> POST bridge
 * - Persists FileSystemDirectoryHandle in IndexedDB for 1-click reconnect after page refresh
 * - Also supports read-only server directory linking for host folders or non-Chromium browsers
 */
"use strict";
(() => {
  const $ = id => document.getElementById(id);
  const DB_NAME = "gpt-local.linked-folder.v1";
  const STORE_NAME = "handles";
  const HANDLE_KEY = "primary";
  const MAX_FILE_BYTES = 4_000_000;
  const MAX_SEARCH_BYTES = 2_000_000;
  const MAX_READ_CHARS = 32_000;
  const IMAGE_EXT_MIMES = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
    ".gif": "image/gif",
  };
  const DOC_EXTS = new Set([".pdf", ".docx", ".hwpx"]);
  const SKIP_NAMES = new Set([".git", "node_modules", ".runtime", "__pycache__", ".venv", "venv", ".ds_store"]);

  function fileExt(name) {
    const idx = String(name || "").lastIndexOf(".");
    return idx >= 0 ? name.slice(idx).toLowerCase() : "";
  }

  function bytesToBase64(bytes) {
    let binary = "";
    const chunk = 0x8000;
    for (let i = 0; i < bytes.length; i += chunk) {
      binary += String.fromCharCode(...bytes.subarray(i, i + chunk));
    }
    return btoa(binary);
  }

  function currentProjectId() {
    return window.GPTWorkspace?.projectId || null;
  }

  function selectedScopeProjectId() {
    const scope = $("lf-scope-select")?.value || "global";
    return scope === "project" ? currentProjectId() : null;
  }
  const SECRET_SUFFIXES = [".dpapi", ".pem", ".key", ".p12", ".pfx"];
  const SECRET_NAMES = new Set([
    ".env", "id_rsa", "id_ed25519", "credentials.json", "auth.json",
    ".git-credentials", ".netrc", ".npmrc", ".pypirc",
  ]);

  let dirHandle = null;           // Active FileSystemDirectoryHandle (browser mode)
  let savedHandle = null;         // Restored handle from IndexedDB awaiting permission
  let sessionId = null;           // Active browser bridge session UUID
  let bridgeController = null;    // AbortController for SSE bridge loop
  let bridgeRunning = false;
  let serverStatus = { connected: false, mode: null, name: "", root: "", online: false };
  let cachedTree = [];            // Flattened recursive file list for UI explorer
  let selectedPreviewPath = null;

  function isSecretName(name) {
    const low = String(name || "").toLowerCase();
    return SECRET_NAMES.has(low) || low.startsWith(".env.") || SECRET_SUFFIXES.some(s => low.endsWith(s));
  }

  function isSkippedName(name) {
    const low = String(name || "").toLowerCase();
    return SKIP_NAMES.has(low) || isSecretName(low);
  }

  function cleanRelPath(value, allowRoot = false) {
    if (typeof value !== "string" || value.length > 4096 || value.includes("\0")) {
      throw new Error("연결 폴더 내 경로를 확인하세요.");
    }
    const raw = value.trim().replace(/\\/g, "/");
    if (!raw || raw === "." || raw === "./") {
      if (allowRoot) return ".";
      throw new Error("읽을 파일 경로를 지정하세요.");
    }
    if (raw.startsWith("/") || /^[A-Za-z]:/.test(raw)) {
      throw new Error("연결 폴더 기준 상대 경로를 사용하세요.");
    }
    const parts = raw.split("/").filter(p => p && p !== ".");
    if (!parts.length) {
      if (allowRoot) return ".";
      throw new Error("읽을 파일 경로를 지정하세요.");
    }
    if (parts.some(p => p === "..")) throw new Error("연결 폴더 밖의 경로에는 접근할 수 없습니다.");
    if (parts.some(p => p.toLowerCase() === ".git" || isSecretName(p))) {
      throw new Error("인증·비밀 파일은 읽을 수 없습니다.");
    }
    return parts.join("/");
  }

  function globToRegex(pattern) {
    const p = (pattern || "**").replace(/\\/g, "/").replace(/^\/+/, "");
    if (!p || p === "*" || p === "**") return /.*/;
    let out = "^";
    for (let i = 0; i < p.length; ) {
      const ch = p[i];
      if (ch === "*") {
        if (p[i + 1] === "*") {
          if (p[i + 2] === "/") { out += "(?:.*/)?"; i += 3; continue; }
          out += ".*"; i += 2; continue;
        }
        out += "[^/]*"; i += 1;
      } else if (ch === "?") {
        out += "[^/]"; i += 1;
      } else {
        out += ch.replace(/[.+^${}()|[\]\\]/g, "\\$&");
        i += 1;
      }
    }
    out += "$";
    return new RegExp(out);
  }

  function fmtBytes(bytes) {
    bytes = Number(bytes) || 0;
    if (bytes < 1024) return `${bytes} B`;
    if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(1)} KB`;
    return `${(bytes / (1024 * 1024)).toFixed(1)} MB`;
  }

  /* 1. IndexedDB persistence for FileSystemDirectoryHandle */
  function openDB() {
    return new Promise((resolve, reject) => {
      if (!window.indexedDB) { resolve(null); return; }
      const req = indexedDB.open(DB_NAME, 1);
      req.onupgradeneeded = () => {
        if (!req.result.objectStoreNames.contains(STORE_NAME)) {
          req.result.createObjectStore(STORE_NAME);
        }
      };
      req.onsuccess = () => resolve(req.result);
      req.onerror = () => reject(req.error);
    });
  }

  async function saveHandleToDB(handle) {
    try {
      const db = await openDB();
      if (!db) return;
      await new Promise((resolve, reject) => {
        const tx = db.transaction(STORE_NAME, "readwrite");
        tx.objectStore(STORE_NAME).put({ handle, name: handle.name, savedAt: Date.now() }, HANDLE_KEY);
        tx.oncomplete = () => resolve();
        tx.onerror = () => reject(tx.error);
      });
    } catch { /* IndexedDB may be unavailable in private mode. */ }
  }

  async function loadHandleFromDB() {
    try {
      const db = await openDB();
      if (!db) return null;
      return await new Promise((resolve, reject) => {
        const tx = db.transaction(STORE_NAME, "readonly");
        const req = tx.objectStore(STORE_NAME).get(HANDLE_KEY);
        req.onsuccess = () => resolve(req.result?.handle || null);
        req.onerror = () => reject(req.error);
      });
    } catch {
      return null;
    }
  }

  async function clearHandleFromDB() {
    try {
      const db = await openDB();
      if (!db) return;
      await new Promise((resolve, reject) => {
        const tx = db.transaction(STORE_NAME, "readwrite");
        tx.objectStore(STORE_NAME).delete(HANDLE_KEY);
        tx.oncomplete = () => resolve();
        tx.onerror = () => reject(tx.error);
      });
    } catch {}
  }

  /* 2. Direct Browser File System Access Operations (Recursive, Zero Upload) */
  async function resolveDir(rootHandle, relPath) {
    const clean = cleanRelPath(relPath, true);
    if (clean === ".") return { handle: rootHandle, prefix: "" };
    let cur = rootHandle;
    for (const part of clean.split("/")) {
      cur = await cur.getDirectoryHandle(part);
    }
    return { handle: cur, prefix: clean + "/" };
  }

  async function resolveFile(rootHandle, relPath) {
    const clean = cleanRelPath(relPath, false);
    const parts = clean.split("/");
    const fileName = parts.pop();
    let cur = rootHandle;
    for (const part of parts) {
      cur = await cur.getDirectoryHandle(part);
    }
    const fileHandle = await cur.getFileHandle(fileName);
    return { fileHandle, rel: clean };
  }

  async function walkDir(handle, prefix, depth, visitor) {
    if (depth > 64) return false;
    const dirs = [];
    const files = [];
    for await (const [name, entry] of handle.entries()) {
      if (isSkippedName(name)) continue;
      if (entry.kind === "directory") dirs.push([name, entry]);
      else if (entry.kind === "file") files.push([name, entry]);
    }
    const cmp = (a, b) => a[0].toLowerCase().localeCompare(b[0].toLowerCase());
    dirs.sort(cmp);
    files.sort(cmp);

    for (const [name, entry] of dirs) {
      const rel = prefix + name;
      const stop = await visitor({ path: rel, type: "directory", size: 0, handle: entry });
      if (stop === true) return true;
      if (await walkDir(entry, rel + "/", depth + 1, visitor)) return true;
    }
    for (const [name, entry] of files) {
      const rel = prefix + name;
      let size = 0;
      try { size = (await entry.getFile()).size; } catch {}
      const stop = await visitor({ path: rel, type: "file", size, handle: entry });
      if (stop === true) return true;
    }
    return false;
  }

  async function execBrowserOp(op, args) {
    if (!dirHandle) throw new Error("연결된 로컬 폴더가 없습니다.");
    const perm = await dirHandle.queryPermission({ mode: "read" });
    if (perm !== "granted") {
      throw new Error("로컬 폴더 읽기 권한이 만료되었습니다. 브라우저 상단 폴더 버튼에서 권한을 다시 허용해 주세요.");
    }

    if (op === "list") {
      const { handle: base, prefix } = await resolveDir(dirHandle, args.path || ".");
      const offset = args.cursor != null ? Number(args.cursor) : 0;
      if (!Number.isInteger(offset) || offset < 0 || offset > 100000) {
        throw new Error("파일 목록 커서를 확인하세요.");
      }
      const pageLimit = 500;
      const entries = [];
      let seen = 0;
      let truncated = false;
      await walkDir(base, prefix, 0, item => {
        if (seen >= offset) {
          if (entries.length >= pageLimit) {
            truncated = true;
            return true;
          }
          entries.push({ path: item.path, type: item.type, size: item.size });
        }
        seen++;
        return false;
      });
      return {
        folder: dirHandle.name,
        files: entries,
        truncated,
        next_cursor: truncated ? String(offset + pageLimit) : null,
      };
    }

    if (op === "glob") {
      const { handle: base, prefix } = await resolveDir(dirHandle, args.path || ".");
      const matcher = globToRegex(args.glob || "**");
      const limit = Math.max(1, Math.min(500, Number(args.limit) || 200));
      const files = [];
      let truncated = false;
      await walkDir(base, prefix, 0, item => {
        if (item.type !== "file") return false;
        const relToBase = prefix && item.path.startsWith(prefix) ? item.path.slice(prefix.length) : item.path;
        if (matcher.test(relToBase) || matcher.test(item.path)) {
          if (files.length >= limit) {
            truncated = true;
            return true;
          }
          files.push({ path: item.path, size: item.size });
        }
        return false;
      });
      return { folder: dirHandle.name, files, truncated };
    }

    if (op === "search") {
      const { handle: base, prefix } = await resolveDir(dirHandle, args.path || ".");
      let regex;
      try { regex = new RegExp(args.pattern, "i"); }
      catch (err) { throw new Error("정규식 패턴이 올바르지 않습니다: " + err.message); }
      const matcher = globToRegex(args.glob || "**");
      const ctx = Math.max(0, Math.min(10, Number(args.context) || 0));
      const limit = Math.max(1, Math.min(200, Number(args.limit) || 50));
      const matches = [];
      let truncated = false;
      const decoder = new TextDecoder("utf-8", { fatal: false });

      await walkDir(base, prefix, 0, async item => {
        if (item.type !== "file" || item.size > MAX_SEARCH_BYTES) return false;
        const relToBase = prefix && item.path.startsWith(prefix) ? item.path.slice(prefix.length) : item.path;
        if (!matcher.test(relToBase) && !matcher.test(item.path)) return false;
        let buf;
        try {
          const file = await item.handle.getFile();
          buf = new Uint8Array(await file.arrayBuffer());
        } catch { return false; }
        // Skip binary files containing NUL byte in sample/body
        const probeLen = Math.min(buf.length, 8192);
        for (let i = 0; i < probeLen; i++) if (buf[i] === 0) return false;
        const text = decoder.decode(buf).replace(/^\uFEFF/, "").replace(/\r\n/g, "\n");
        const lines = text.split("\n");
        for (let idx = 0; idx < lines.length; idx++) {
          if (regex.test(lines[idx])) {
            if (matches.length >= limit) {
              truncated = true;
              return true;
            }
            const entry = { path: item.path, line: idx + 1, text: lines[idx].slice(0, 400) };
            if (ctx > 0) {
              const lo = Math.max(0, idx - ctx);
              const hi = Math.min(lines.length, idx + ctx + 1);
              entry.context = [];
              for (let n = lo; n < hi; n++) {
                entry.context.push({ line: n + 1, text: lines[n].slice(0, 300) });
              }
            }
            matches.push(entry);
          }
        }
        return false;
      });
      return { folder: dirHandle.name, matches, truncated };
    }

    if (op === "read") {
      const { fileHandle, rel } = await resolveFile(dirHandle, args.path);
      const file = await fileHandle.getFile();
      if (file.size > MAX_FILE_BYTES) {
        throw new Error("파일 읽기 한도는 4 MB입니다.");
      }
      const ext = fileExt(rel);
      const buf = new Uint8Array(await file.arrayBuffer());
      if (IMAGE_EXT_MIMES[ext]) {
        const mime = IMAGE_EXT_MIMES[ext];
        return {
          folder: dirHandle.name,
          path: rel,
          kind: "image",
          mime,
          bytes: file.size,
          image_data_url: `data:${mime};base64,${bytesToBase64(buf)}`,
          note: "연결 폴더의 이미지 파일을 불러왔습니다.",
        };
      }
      if (DOC_EXTS.has(ext)) {
        return {
          folder: dirHandle.name,
          path: rel,
          kind: "document_raw",
          bytes: file.size,
          data_b64: bytesToBase64(buf),
        };
      }
      const probeLen = Math.min(buf.length, 16384);
      for (let i = 0; i < probeLen; i++) {
        if (buf[i] === 0) {
          return {
            folder: dirHandle.name,
            path: rel,
            binary: true,
            bytes: file.size,
            mime: file.type || "application/octet-stream",
            note: "바이너리 파일이므로 텍스트로 읽을 수 없습니다.",
          };
        }
      }
      let text;
      try {
        text = new TextDecoder("utf-8", { fatal: true }).decode(buf).replace(/^\uFEFF/, "").replace(/\r\n/g, "\n");
      } catch {
        return {
          folder: dirHandle.name,
          path: rel,
          binary: true,
          bytes: file.size,
          note: "UTF-8 텍스트 파일이 아닙니다.",
        };
      }
      const offset = Math.max(1, Number(args.offset) || 1);
      const limit = Math.max(1, Math.min(2000, Number(args.limit) || 300));
      const rawLines = text.split("\n");
      const slice = rawLines.slice(offset - 1, offset - 1 + limit);
      const chunk = slice.join("\n");
      const charTruncated = chunk.length > MAX_READ_CHARS;
      const visible = charTruncated ? chunk.slice(0, MAX_READ_CHARS) : chunk;
      const completedLines = visible ? visible.split("\n").length : 0;
      return {
        folder: dirHandle.name,
        path: rel,
        content: visible,
        offset,
        end_line: offset - 1 + completedLines,
        total_lines: rawLines.length,
        bytes: file.size,
        truncated: charTruncated || (offset - 1 + limit < rawLines.length),
      };
    }

    throw new Error("알 수 없는 연결 폴더 요청입니다: " + op);
  }

  /* 3. Live SSE Bridge Loop (Browser <-> Server) */
  function stopBridge() {
    bridgeRunning = false;
    if (bridgeController) {
      bridgeController.abort();
      bridgeController = null;
    }
  }

  async function registerBrowserBridge() {
    if (!dirHandle || !window.GPTAgent) return false;
    if (!sessionId) sessionId = crypto.randomUUID();
    const project_id = selectedScopeProjectId();
    const data = await window.GPTAgent.api("/api/linked-folder/connect", {
      mode: "browser",
      session_id: sessionId,
      name: dirHandle.name,
      ...(project_id ? { project_id } : {}),
    });
    if (data?.folder) serverStatus = data.folder;
    syncUI();
    return true;
  }

  async function handleBridgeRequest(req) {
    if (!req?.req_id || !sessionId) return;
    try {
      const result = await execBrowserOp(req.op, req.args || {});
      await window.GPTAgent.api("/api/linked-folder/respond", {
        session_id: sessionId,
        req_id: req.req_id,
        ok: true,
        result,
      });
    } catch (err) {
      await window.GPTAgent.api("/api/linked-folder/respond", {
        session_id: sessionId,
        req_id: req.req_id,
        ok: false,
        error: err?.message || "폴더를 읽지 못했습니다.",
      }).catch(() => {});
    }
  }

  async function startBridgeLoop() {
    stopBridge();
    if (!dirHandle || !sessionId) return;
    bridgeRunning = true;
    let attempts = 0;

    while (bridgeRunning && dirHandle && sessionId) {
      bridgeController = new AbortController();
      let closedByServer = false;
      try {
        const resp = await fetch(`/api/linked-folder/stream?session_id=${encodeURIComponent(sessionId)}`, {
          signal: bridgeController.signal,
        });
        if (!resp.ok) throw new Error(`HTTP ${resp.status}`);
        const reader = resp.body.getReader();
        const decoder = new TextDecoder();
        let buffer = "";
        attempts = 0;
        try {
          while (bridgeRunning) {
            const { done, value } = await reader.read();
            if (done) break;
            buffer += decoder.decode(value, { stream: true }).replace(/\r\n/g, "\n");
            let end;
            while ((end = buffer.indexOf("\n\n")) >= 0) {
              const block = buffer.slice(0, end);
              buffer = buffer.slice(end + 2);
              let evType = "message";
              const dataLines = [];
              for (const line of block.split("\n")) {
                if (line.startsWith("event:")) evType = line.slice(6).trim();
                else if (line.startsWith("data:")) dataLines.push(line.slice(5).trimStart());
              }
              if (evType === "closed") {
                closedByServer = true;
                break;
              }
              if (evType === "request" && dataLines.length) {
                try {
                  const payload = JSON.parse(dataLines.join("\n"));
                  handleBridgeRequest(payload);
                } catch {}
              }
            }
            if (closedByServer) break;
          }
        } finally {
          reader.releaseLock();
        }
        if (closedByServer && bridgeRunning && dirHandle) {
          // Server may have restarted — re-register seamlessly if permission still granted.
          const perm = await dirHandle.queryPermission({ mode: "read" }).catch(() => "denied");
          if (perm === "granted") {
            await registerBrowserBridge().catch(() => {});
          } else {
            savedHandle = dirHandle;
            dirHandle = null;
            stopBridge();
            syncUI();
            return;
          }
        }
      } catch (err) {
        if (!bridgeRunning || err?.name === "AbortError") return;
        attempts++;
        await new Promise(r => setTimeout(r, Math.min(4000, 400 * attempts)));
        if (bridgeRunning && dirHandle && attempts >= 2) {
          await registerBrowserBridge().catch(() => {});
        }
      }
    }
  }

  /* 4. UI: Topbar Pill + Workspace Button + Dedicated Read-Only Explorer Modal */
  const topbarBtn = document.createElement("button");
  topbarBtn.id = "linked-folder-btn";
  topbarBtn.className = "linked-folder-btn";
  topbarBtn.type = "button";
  topbarBtn.title = "업로드 없이 폴더 전체와 하위 폴더를 읽기 전용으로 연결";
  topbarBtn.innerHTML = '<span class="linked-folder-dot" aria-hidden="true"></span><span id="linked-folder-label">폴더 연결</span>';
  const agentOpenBtn = $("agent-open");
  if (agentOpenBtn) agentOpenBtn.before(topbarBtn);
  else document.querySelector(".topbar-right")?.prepend(topbarBtn);

  const wsActions = document.querySelector("#agent-files .agent-actions");
  if (wsActions) {
    const wsBtn = document.createElement("button");
    wsBtn.id = "agent-link-folder";
    wsBtn.type = "button";
    wsBtn.textContent = "폴더 연결";
    wsBtn.title = "업로드 없이 폴더 읽기 권한 연결";
    wsBtn.addEventListener("click", () => openDialog());
    wsActions.append(wsBtn);
  }

  const dialog = document.createElement("dialog");
  dialog.id = "linked-folder-dialog";
  dialog.className = "linked-folder-dialog";
  dialog.setAttribute("aria-labelledby", "linked-folder-title");
  dialog.innerHTML = `
    <div class="linked-folder-shell">
      <header class="linked-folder-header">
        <div>
          <h2 id="linked-folder-title">로컬 폴더 연결 (읽기 전용)</h2>
          <p class="linked-folder-subtitle">파일을 서버에 업로드하지 않고, 선택한 폴더 및 모든 하위 폴더에 실시간 읽기 권한으로 접근합니다.</p>
        </div>
        <button id="close-linked-folder" class="icon-button" type="button" aria-label="닫기">×</button>
      </header>
      <div class="linked-folder-body">
        <section class="linked-folder-card">
          <div class="linked-folder-status-row">
            <div class="linked-folder-status-info">
              <strong id="lf-status-title">연결된 폴더 없음</strong>
              <small id="lf-status-meta">내 컴퓨터 폴더를 선택하면 AI가 하위 폴더까지 필요한 파일만 직접 읽습니다.</small>
            </div>
            <div class="linked-folder-actions">
              <select id="lf-scope-select" class="linked-folder-scope" aria-label="연결 범위" title="연결 폴더 적용 범위">
                <option value="global">전체 공용</option>
                <option value="project">현재 프로젝트 전용</option>
              </select>
              <button id="lf-pick-browser" class="linked-folder-primary" type="button">내 컴퓨터 폴더 선택</button>
              <button id="lf-regrant" class="linked-folder-primary" type="button" hidden>권한 다시 허용</button>
              <button id="lf-refresh" class="linked-folder-secondary" type="button" hidden>새로고침</button>
              <button id="lf-disconnect" class="linked-folder-danger" type="button" hidden>연결 해제</button>
            </div>
          </div>
          <p id="lf-browser-note" class="linked-folder-note" hidden></p>
          <p id="lf-error" class="linked-folder-error" role="alert" hidden></p>

          <details id="lf-server-details" class="linked-folder-server">
            <summary>서버 폴더 경로 직접 연결 (읽기 전용 · 선택)</summary>
            <form id="lf-server-form" class="linked-folder-server-form">
              <input id="lf-server-path" type="text" placeholder="예: /home/user/my-project" maxlength="4096" autocomplete="off" spellcheck="false">
              <button id="lf-server-connect" class="linked-folder-secondary" type="submit">경로 연결</button>
            </form>
            <small class="linked-folder-note">서버 호스트에 이미 있는 폴더를 복사/업로드 없이 읽기 전용으로 연결합니다. (앱 데이터·비밀 파일 자동 차단)</small>
          </details>
        </section>

        <section id="lf-explorer" class="linked-folder-explorer" hidden>
          <div class="linked-folder-explorer-bar">
            <input id="lf-filter" type="search" placeholder="하위 폴더·파일 경로 필터…" autocomplete="off">
            <span id="lf-count" class="linked-folder-count"></span>
          </div>
          <div class="linked-folder-split">
            <div id="lf-tree" class="linked-folder-tree" role="tree" aria-label="연결된 폴더 파일 목록"></div>
            <div class="linked-folder-preview">
              <div class="linked-folder-preview-head">
                <strong id="lf-preview-path">파일을 선택해 미리보기</strong>
                <small id="lf-preview-meta"></small>
              </div>
              <pre id="lf-preview-code" class="linked-folder-preview-code"></pre>
            </div>
          </div>
        </section>
      </div>
      <footer class="linked-folder-footer">
        <span class="linked-folder-footer-hint">읽기 전용 · .git / node_modules / .env / 인증 키 파일 자동 제외</span>
        <button id="lf-done-btn" class="linked-folder-primary" type="button">닫기</button>
      </footer>
    </div>
  `;
  document.body.append(dialog);

  function setError(msg) {
    const el = $("lf-error");
    el.textContent = msg || "";
    el.hidden = !msg;
  }

  function syncUI() {
    const label = $("linked-folder-label");
    const hasLiveBrowser = !!(dirHandle && serverStatus.connected && serverStatus.mode === "browser");
    const hasLiveServer = !!(serverStatus.connected && serverStatus.mode === "server");
    const hasLive = hasLiveBrowser || hasLiveServer;
    const needsRegrant = !hasLive && !!savedHandle;

    topbarBtn.classList.toggle("is-connected", hasLive);
    topbarBtn.classList.toggle("is-pending", needsRegrant);
    if (hasLive) {
      const name = hasLiveBrowser ? dirHandle.name : serverStatus.name;
      label.textContent = name;
      topbarBtn.title = `연결된 읽기 전용 폴더: ${name} (${hasLiveBrowser ? "내 컴퓨터 실시간 접근" : serverStatus.root})`;
    } else if (needsRegrant) {
      label.textContent = `${savedHandle.name} · 재연결`;
      topbarBtn.title = `이전에 연결한 '${savedHandle.name}' 폴더의 읽기 권한을 다시 허용하세요.`;
    } else {
      label.textContent = "폴더 연결";
      topbarBtn.title = "업로드 없이 폴더 전체와 하위 폴더를 읽기 전용으로 연결";
    }

    const canPick = typeof window.showDirectoryPicker === "function";
    $("lf-pick-browser").hidden = !canPick;
    $("lf-pick-browser").textContent = hasLive ? "다른 폴더 선택" : "내 컴퓨터 폴더 선택";
    $("lf-regrant").hidden = !needsRegrant;
    if (needsRegrant) $("lf-regrant").textContent = `'${savedHandle.name}' 다시 허용`;
    $("lf-refresh").hidden = !hasLive;
    $("lf-disconnect").hidden = !hasLive && !needsRegrant;
    $("lf-explorer").hidden = !hasLive;

    const note = $("lf-browser-note");
    if (!canPick) {
      note.textContent = "현재 브라우저는 로컬 폴더 직접 선택(File System Access API)을 지원하지 않습니다. Chrome/Edge를 사용하거나 아래 '서버 폴더 경로 직접 연결'을 이용하세요.";
      note.hidden = false;
      $("lf-server-details").open = true;
    } else {
      note.hidden = true;
    }

    if (hasLiveBrowser) {
      const scopeTag = serverStatus.scope === "project" ? " · 현재 프로젝트 전용" : " · 전체 공용";
      $("lf-status-title").textContent = `● ${dirHandle.name}`;
      $("lf-status-meta").textContent = `내 컴퓨터 폴더${scopeTag} · 실시간 읽기 전용 (텍스트·문서·이미지 지원)`;
    } else if (hasLiveServer) {
      const scopeTag = serverStatus.scope === "project" ? " · 현재 프로젝트 전용" : " · 전체 공용";
      $("lf-status-title").textContent = `● ${serverStatus.name}`;
      $("lf-status-meta").textContent = `서버 폴더 (${serverStatus.root})${scopeTag} · 읽기 전용 연결`;
    } else if (needsRegrant) {
      $("lf-status-title").textContent = `○ ${savedHandle.name} (권한 확인 필요)`;
      $("lf-status-meta").textContent = "새로고침 후 보안상 읽기 권한을 1회 다시 허용해야 합니다.";
    } else {
      $("lf-status-title").textContent = "연결된 폴더 없음";
      $("lf-status-meta").textContent = "폴더를 연결하면 AI가 모든 하위 폴더의 텍스트·PDF/DOCX/HWPX·이미지를 업로드 없이 직접 읽습니다.";
    }
    const scopeSel = $("lf-scope-select");
    if (scopeSel) {
      const projOpt = scopeSel.querySelector('option[value="project"]');
      if (projOpt) projOpt.disabled = !currentProjectId();
      if (!currentProjectId() && scopeSel.value === "project") scopeSel.value = "global";
      if (hasLive && serverStatus.scope) scopeSel.value = serverStatus.scope === "project" && currentProjectId() ? "project" : "global";
    }
  }

  function renderTree() {
    const query = ($("lf-filter").value || "").trim().toLowerCase();
    const list = query
      ? cachedTree.filter(item => item.path.toLowerCase().includes(query))
      : cachedTree;
    const fileCount = cachedTree.filter(i => i.type === "file").length;
    const dirCount = cachedTree.filter(i => i.type === "directory").length;
    $("lf-count").textContent = query
      ? `검색 ${list.length}건 / 전체 파일 ${fileCount}개 · 하위 폴더 ${dirCount}개`
      : `파일 ${fileCount}개 · 하위 폴더 ${dirCount}개`;

    const tree = $("lf-tree");
    tree.replaceChildren();
    if (!list.length) {
      const empty = document.createElement("p");
      empty.className = "linked-folder-empty";
      empty.textContent = query ? "일치하는 파일이 없습니다." : "표시할 파일이 없습니다.";
      tree.append(empty);
      return;
    }
    const maxRender = 400;
    for (const item of list.slice(0, maxRender)) {
      const depth = Math.max(0, item.path.split("/").length - 1);
      const row = document.createElement("button");
      row.type = "button";
      row.className = "linked-folder-row" + (item.type === "directory" ? " is-dir" : "") + (selectedPreviewPath === item.path ? " is-selected" : "");
      row.style.paddingLeft = `${10 + Math.min(depth, 8) * 14}px`;
      row.title = item.path;
      const name = document.createElement("span");
      name.className = "linked-folder-row-name";
      const leaf = item.path.split("/").at(-1);
      name.textContent = (item.type === "directory" ? "▸ " : "") + (query ? item.path : leaf);
      row.append(name);
      if (item.type === "file") {
        const size = document.createElement("small");
        size.textContent = fmtBytes(item.size);
        row.append(size);
        row.onclick = () => previewFile(item.path);
      } else {
        row.disabled = true;
      }
      tree.append(row);
    }
    if (list.length > maxRender) {
      const more = document.createElement("p");
      more.className = "linked-folder-empty";
      more.textContent = `상위 ${maxRender}개 항목을 표시 중입니다. 위 검색창으로 좁혀 보세요.`;
      tree.append(more);
    }
  }

  async function refreshTree() {
    setError("");
    $("lf-tree").innerHTML = '<p class="linked-folder-empty">폴더 구조 불러오는 중…</p>';
    try {
      const all = [];
      let cursor = null;
      for (let page = 0; page < 6; page++) {
        let res;
        if (dirHandle && serverStatus.mode === "browser") {
          res = await execBrowserOp("list", { path: ".", cursor });
        } else if (serverStatus.connected && serverStatus.mode === "server") {
          const pid = currentProjectId();
          res = await window.GPTAgent.api("/api/linked-folder/browse", { op: "list", path: ".", cursor, ...(pid ? { project_id: pid } : {}) });
        } else {
          break;
        }
        all.push(...(res.files || []));
        if (!res.next_cursor) break;
        cursor = res.next_cursor;
      }
      cachedTree = all;
      renderTree();
    } catch (err) {
      cachedTree = [];
      renderTree();
      setError(err.message || "폴더 목록을 불러오지 못했습니다.");
    }
  }

  async function previewFile(path) {
    selectedPreviewPath = path;
    renderTree();
    $("lf-preview-path").textContent = path;
    $("lf-preview-meta").textContent = "읽는 중…";
    $("lf-preview-code").textContent = "";
    try {
      const pid = currentProjectId();
      const res = (dirHandle && serverStatus.mode === "browser")
        ? await execBrowserOp("read", { path, offset: 1, limit: 400 })
        : await window.GPTAgent.api("/api/linked-folder/browse", { op: "read", path, offset: 1, limit: 400, ...(pid ? { project_id: pid } : {}) });
      const codeEl = $("lf-preview-code");
      codeEl.replaceChildren();
      if (res.kind === "image" && res.image_data_url) {
        $("lf-preview-meta").textContent = `이미지 · ${fmtBytes(res.bytes)}`;
        const img = document.createElement("img");
        img.src = res.image_data_url;
        img.alt = path;
        img.style.maxWidth = "100%";
        img.style.borderRadius = "8px";
        codeEl.append(img);
      } else if (res.kind === "document_raw") {
        $("lf-preview-meta").textContent = `문서 · ${fmtBytes(res.bytes)}`;
        codeEl.textContent = "PDF/DOCX/HWPX 문서입니다. AI가 이 파일을 읽을 때 자동으로 텍스트를 추출합니다.";
      } else if (res.binary) {
        $("lf-preview-meta").textContent = fmtBytes(res.bytes);
        codeEl.textContent = res.note || "바이너리 파일입니다.";
      } else {
        $("lf-preview-meta").textContent = `${res.total_lines || 0}줄 · ${fmtBytes(res.bytes)}${res.truncated ? " (일부)" : ""}`;
        codeEl.textContent = res.content || "(빈 파일)";
      }
    } catch (err) {
      $("lf-preview-meta").textContent = "오류";
      $("lf-preview-code").textContent = err.message || "파일을 읽지 못했습니다.";
    }
  }

  async function activateBrowserHandle(handle) {
    const perm = await handle.requestPermission({ mode: "read" });
    if (perm !== "granted") {
      throw new Error("폴더 읽기 권한이 거부되었습니다.");
    }
    dirHandle = handle;
    savedHandle = null;
    await saveHandleToDB(handle);
    await registerBrowserBridge();
    startBridgeLoop();
    selectedPreviewPath = null;
    $("lf-preview-path").textContent = "파일을 선택해 미리보기";
    $("lf-preview-meta").textContent = "";
    $("lf-preview-code").textContent = "";
    syncUI();
    await refreshTree();
  }

  async function pickBrowserFolder() {
    setError("");
    if (typeof window.showDirectoryPicker !== "function") {
      setError("현재 브라우저는 폴더 직접 연결을 지원하지 않습니다.");
      return;
    }
    try {
      const handle = await window.showDirectoryPicker({ mode: "read" });
      await activateBrowserHandle(handle);
    } catch (err) {
      if (err?.name === "AbortError") return;
      setError(err?.message || "폴더를 연결하지 못했습니다.");
    }
  }

  async function regrantSavedFolder() {
    setError("");
    if (!savedHandle) return;
    try {
      await activateBrowserHandle(savedHandle);
    } catch (err) {
      setError(err?.message || "권한을 다시 허용하지 못했습니다.");
    }
  }

  async function disconnectFolder() {
    setError("");
    const prevSession = sessionId;
    stopBridge();
    dirHandle = null;
    savedHandle = null;
    sessionId = null;
    cachedTree = [];
    selectedPreviewPath = null;
    await clearHandleFromDB();
    try {
      const disconnectBody = serverStatus.scope === "project" && currentProjectId() ? { project_id: currentProjectId() } : {};
      const data = await window.GPTAgent.api("/api/linked-folder/disconnect", disconnectBody);
      if (data?.folder) serverStatus = data.folder;
      else serverStatus = { connected: false, mode: null, name: "", root: "", online: false };
    } catch {
      serverStatus = { connected: false, mode: null, name: "", root: "", online: false };
      if (prevSession) {
        fetch("/api/linked-folder/disconnect", {
          method: "POST",
          headers: { "Content-Type": "application/json", "X-GPT-Request": "1" },
          body: JSON.stringify({ session_id: prevSession }),
        }).catch(() => {});
      }
    }
    syncUI();
  }

  async function openDialog() {
    setError("");
    dialog.showModal();
    await syncFromServer();
    if (serverStatus.connected) await refreshTree();
  }

  async function syncFromServer() {
    if (!window.GPTAgent) return;
    try {
      const pid = currentProjectId();
      const qs = pid ? "?project_id=" + encodeURIComponent(pid) : "";
      const data = await window.GPTAgent.api("/api/linked-folder" + qs);
      if (data?.folder) serverStatus = data.folder;
    } catch {}
    syncUI();
  }

  topbarBtn.addEventListener("click", () => {
    if (!dirHandle && savedHandle && !serverStatus.connected) {
      openDialog();
      return;
    }
    openDialog();
  });
  $("close-linked-folder").addEventListener("click", () => dialog.close());
  $("lf-done-btn").addEventListener("click", () => dialog.close());
  $("lf-pick-browser").addEventListener("click", pickBrowserFolder);
  $("lf-regrant").addEventListener("click", regrantSavedFolder);
  $("lf-refresh").addEventListener("click", refreshTree);
  $("lf-disconnect").addEventListener("click", disconnectFolder);
  $("lf-filter").addEventListener("input", renderTree);
  $("lf-server-form").addEventListener("submit", async event => {
    event.preventDefault();
    setError("");
    const root = $("lf-server-path").value.trim();
    if (!root) { setError("연결할 서버 폴더의 절대 경로를 입력하세요."); return; }
    $("lf-server-connect").disabled = true;
    try {
      stopBridge();
      dirHandle = null;
      savedHandle = null;
      sessionId = null;
      await clearHandleFromDB();
      const project_id = selectedScopeProjectId();
      const data = await window.GPTAgent.api("/api/linked-folder/connect", {
        mode: "server",
        root,
        ...(project_id ? { project_id } : {}),
      });
      if (data?.folder) serverStatus = data.folder;
      selectedPreviewPath = null;
      syncUI();
      await refreshTree();
    } catch (err) {
      setError(err.message || "서버 폴더를 연결하지 못했습니다.");
    } finally {
      $("lf-server-connect").disabled = false;
    }
  });

  window.addEventListener("pagehide", () => {
    if (sessionId && navigator.sendBeacon) {
      const blob = new Blob([JSON.stringify({ session_id: sessionId })], { type: "application/json" });
      navigator.sendBeacon("/api/linked-folder/disconnect", blob);
    }
  });

  async function init() {
    await syncFromServer();
    if (serverStatus.connected && serverStatus.mode === "server") return;
    const restored = await loadHandleFromDB();
    if (!restored) return;
    try {
      const perm = await restored.queryPermission({ mode: "read" });
      if (perm === "granted") {
        dirHandle = restored;
        await registerBrowserBridge();
        startBridgeLoop();
      } else {
        savedHandle = restored;
      }
    } catch {
      savedHandle = restored;
    }
    syncUI();
  }

  window.addEventListener("gpt-agent-ready", init);
  window.addEventListener("gpt-projects-changed", () => { syncFromServer(); });
  window.addEventListener("gpt-agent-chat", () => { syncFromServer(); });

  window.GPTLinkedFolder = {
    open: openDialog,
    status: () => ({ ...serverStatus, hasBrowserHandle: !!dirHandle, needsRegrant: !dirHandle && !!savedHandle }),
    listCachedFiles: () => cachedTree.map((entry) => ({
      ...entry,
      display: (serverStatus.name ? serverStatus.name + "/" : "") + entry.path,
    })),
    async ensureReady() {
      if (dirHandle && !bridgeRunning) {
        await registerBrowserBridge();
        startBridgeLoop();
      }
    },
  };
})();
