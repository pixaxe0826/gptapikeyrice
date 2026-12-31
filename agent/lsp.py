"""Language Server Protocol (LSP) stdio client + built-in semantic analyzer fallback.

Spawns real JSON-RPC 2.0 stdio language servers when installed or configured
(pyright-langserver, basedpyright-langserver, pylsp, typescript-language-server,
gopls, rust-analyzer, clangd) and falls back cleanly to a zero-dependency AST/syntax
semantic analyzer for Python and JS/TS when no external LSP server is present.
"""
import ast
import json
import os
from pathlib import Path
import queue
import re
import shutil
import subprocess
import threading
import time
from urllib.parse import quote, unquote, urlparse

from provider import APIError
from runtime_paths import bundled_ruff
from secure_backends import private_write
from .files import MAX_FILE, SKIP, redact, secret_name

S = {'type': 'string'}
I = {'type': 'integer'}
B = {'type': 'boolean'}

LSP_TOOLS = [
    {
        'type': 'function',
        'name': 'lsp_diagnostics',
        'description': (
            'Get real-time compiler, type, syntax, and lint diagnostics for a project file '
            'via an active Language Server (LSP) or built-in semantic analyzer.'
        ),
        'strict': True,
        'parameters': {
            'type': 'object',
            'properties': {'path': S},
            'required': ['path'],
            'additionalProperties': False,
        },
    },
    {
        'type': 'function',
        'name': 'lsp_definition',
        'description': (
            'Jump to symbol definition at a 1-based line and character column in a project file '
            'using LSP or semantic AST lookup.'
        ),
        'strict': True,
        'parameters': {
            'type': 'object',
            'properties': {'path': S, 'line': I, 'character': I},
            'required': ['path', 'line', 'character'],
            'additionalProperties': False,
        },
    },
    {
        'type': 'function',
        'name': 'lsp_references',
        'description': (
            'Find project-wide references to the symbol at a 1-based line and character column '
            'using LSP or semantic lookup.'
        ),
        'strict': True,
        'parameters': {
            'type': 'object',
            'properties': {'path': S, 'line': I, 'character': I, 'include_declaration': B},
            'required': ['path', 'line', 'character', 'include_declaration'],
            'additionalProperties': False,
        },
    },
    {
        'type': 'function',
        'name': 'lsp_hover',
        'description': 'Inspect symbol type signature and documentation at a 1-based line and column.',
        'strict': True,
        'parameters': {
            'type': 'object',
            'properties': {'path': S, 'line': I, 'character': I},
            'required': ['path', 'line', 'character'],
            'additionalProperties': False,
        },
    },
    {
        'type': 'function',
        'name': 'lsp_symbols',
        'description': (
            'List document symbols (pass path) or search workspace symbols (pass query and empty path) '
            'via LSP or semantic AST indexing.'
        ),
        'strict': True,
        'parameters': {
            'type': 'object',
            'properties': {'path': S, 'query': S},
            'required': ['path', 'query'],
            'additionalProperties': False,
        },
    },
]

EXT_LANGUAGE = {
    '.py': 'python', '.pyi': 'python', '.pyw': 'python',
    '.ts': 'typescript', '.tsx': 'typescript', '.mts': 'typescript', '.cts': 'typescript',
    '.js': 'javascript', '.jsx': 'javascript', '.mjs': 'javascript', '.cjs': 'javascript',
    '.go': 'go',
    '.rs': 'rust',
    '.c': 'c', '.h': 'c', '.cc': 'cpp', '.cpp': 'cpp', '.cxx': 'cpp', '.hpp': 'cpp',
}

DEFAULT_SERVERS = {
    'python': [
        ['basedpyright-langserver', '--stdio'],
        ['pyright-langserver', '--stdio'],
        ['pylsp'],
        ['jedi-language-server'],
    ],
    'typescript': [['typescript-language-server', '--stdio']],
    'javascript': [['typescript-language-server', '--stdio']],
    'go': [['gopls']],
    'rust': [['rust-analyzer']],
    'c': [['clangd']],
    'cpp': [['clangd']],
}

SEVERITY_MAP = {1: 'error', 2: 'warning', 3: 'information', 4: 'hint'}
SYMBOL_KIND_MAP = {
    1: 'file', 2: 'module', 3: 'namespace', 4: 'package', 5: 'class', 6: 'method',
    7: 'property', 8: 'field', 9: 'constructor', 10: 'enum', 11: 'interface',
    12: 'function', 13: 'variable', 14: 'constant',
}


def path_to_uri(path: Path) -> str:
    return 'file://' + quote(str(path.resolve()), safe='/:')


def uri_to_path(uri: str) -> Path | None:
    if not isinstance(uri, str) or not uri.startswith('file://'):
        return None
    parsed = urlparse(uri)
    return Path(unquote(parsed.path))


class LSPConnection:
    """Real JSON-RPC 2.0 stdio client for a single (workspace, language) LSP process."""

    def __init__(self, root: Path, language: str, argv: list[str], *, timeout=8.0):
        self.root = root.resolve()
        self.language = language
        self.argv = list(argv)
        self.timeout = timeout
        self.server_name = Path(argv[0]).name
        self.proc = subprocess.Popen(
            self.argv,
            cwd=str(self.root),
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
        )
        self._write_lock = threading.Lock()
        self._pending_lock = threading.Lock()
        self._next_id = 1
        self._pending: dict[int, queue.Queue] = {}
        self._opened_versions: dict[str, int] = {}
        self._diagnostics: dict[str, list[dict]] = {}
        self._diag_events: dict[str, threading.Event] = {}
        self.capabilities = {}
        self.last_used = time.monotonic()
        self.closed = False
        self._reader = threading.Thread(target=self._read_loop, name=f'lsp-{language}', daemon=True)
        self._reader.start()
        self._initialize()

    def alive(self):
        return not self.closed and self.proc.poll() is None

    def _send(self, payload: dict):
        body = json.dumps(payload, separators=(',', ':')).encode('utf-8')
        header = f'Content-Length: {len(body)}\r\n\r\n'.encode('ascii')
        with self._write_lock:
            if self.closed or self.proc.stdin is None:
                raise RuntimeError('LSP connection closed')
            self.proc.stdin.write(header + body)
            self.proc.stdin.flush()

    def _read_exact(self, n: int):
        buf = bytearray()
        while len(buf) < n:
            chunk = self.proc.stdout.read(n - len(buf))
            if not chunk:
                return None
            buf.extend(chunk)
        return bytes(buf)

    def _read_message(self):
        headers = {}
        while True:
            line = self.proc.stdout.readline()
            if not line:
                return None
            if line in (b'\r\n', b'\n'):
                break
            decoded = line.decode('ascii', errors='replace').strip()
            if ':' in decoded:
                k, v = decoded.split(':', 1)
                headers[k.strip().lower()] = v.strip()
        length = int(headers.get('content-length', '0'))
        if length <= 0 or length > 20_000_000:
            return None
        raw = self._read_exact(length)
        if raw is None:
            return None
        return json.loads(raw.decode('utf-8', errors='replace'))

    def _read_loop(self):
        try:
            while not self.closed:
                msg = self._read_message()
                if msg is None:
                    break
                if 'id' in msg and ('result' in msg or 'error' in msg):
                    req_id = msg['id']
                    with self._pending_lock:
                        q = self._pending.pop(req_id, None)
                    if q is not None:
                        q.put(msg)
                elif 'method' in msg:
                    self._handle_server_message(msg)
        except Exception:
            pass
        finally:
            self.closed = True
            with self._pending_lock:
                for q in self._pending.values():
                    q.put({'error': {'message': 'LSP process terminated'}})
                self._pending.clear()

    def _handle_server_message(self, msg: dict):
        method = msg.get('method')
        params = msg.get('params') or {}
        if method == 'textDocument/publishDiagnostics':
            uri = params.get('uri', '')
            diags = params.get('diagnostics') or []
            self._diagnostics[uri] = diags
            ev = self._diag_events.get(uri)
            if ev:
                ev.set()
            return
        # Reply cleanly to server-initiated requests so the server doesn't block
        if 'id' in msg:
            result = None
            if method == 'workspace/configuration':
                items = params.get('items') or []
                result = [{} for _ in items]
            try:
                self._send({'jsonrpc': '2.0', 'id': msg['id'], 'result': result})
            except Exception:
                pass

    def request(self, method: str, params: dict, *, timeout=None):
        self.last_used = time.monotonic()
        with self._pending_lock:
            req_id = self._next_id
            self._next_id += 1
            q = queue.Queue(1)
            self._pending[req_id] = q
        self._send({'jsonrpc': '2.0', 'id': req_id, 'method': method, 'params': params})
        try:
            resp = q.get(timeout=timeout or self.timeout)
        except queue.Empty:
            with self._pending_lock:
                self._pending.pop(req_id, None)
            raise TimeoutError(f'LSP request timed out: {method}') from None
        if 'error' in resp and resp['error']:
            raise RuntimeError(resp['error'].get('message', str(resp['error'])))
        return resp.get('result')

    def notify(self, method: str, params: dict):
        self.last_used = time.monotonic()
        self._send({'jsonrpc': '2.0', 'method': method, 'params': params})

    def _initialize(self):
        root_uri = path_to_uri(self.root)
        res = self.request('initialize', {
            'processId': os.getpid(),
            'rootUri': root_uri,
            'workspaceFolders': [{'uri': root_uri, 'name': self.root.name}],
            'capabilities': {
                'textDocument': {
                    'synchronization': {'didSave': True},
                    'publishDiagnostics': {'relatedInformation': False},
                    'diagnostic': {},
                    'definition': {'linkSupport': False},
                    'references': {},
                    'hover': {'contentFormat': ['markdown', 'plaintext']},
                    'documentSymbol': {'hierarchicalDocumentSymbolSupport': True},
                },
                'workspace': {'symbol': {}, 'workspaceFolders': True},
            },
        }, timeout=10.0)
        self.capabilities = (res or {}).get('capabilities') or {}
        self.notify('initialized', {})

    def sync_document(self, target: Path, text: str):
        uri = path_to_uri(target)
        ev = self._diag_events.setdefault(uri, threading.Event())
        ev.clear()
        if uri not in self._opened_versions:
            self._opened_versions[uri] = 1
            self.notify('textDocument/didOpen', {
                'textDocument': {
                    'uri': uri, 'languageId': self.language, 'version': 1, 'text': text,
                },
            })
        else:
            ver = self._opened_versions[uri] + 1
            self._opened_versions[uri] = ver
            self.notify('textDocument/didChange', {
                'textDocument': {'uri': uri, 'version': ver},
                'contentChanges': [{'text': text}],
            })
            self.notify('textDocument/didSave', {
                'textDocument': {'uri': uri},
                'text': text,
            })
        return uri, ev

    def diagnostics(self, target: Path, text: str, *, wait_seconds=1.5):
        uri, ev = self.sync_document(target, text)
        # Prefer pull diagnostics if server advertises diagnosticProvider
        if self.capabilities.get('diagnosticProvider'):
            try:
                pulled = self.request('textDocument/diagnostic', {'textDocument': {'uri': uri}}, timeout=4.0)
                if isinstance(pulled, dict) and isinstance(pulled.get('items'), list):
                    return pulled['items']
            except Exception:
                pass
        ev.wait(timeout=wait_seconds)
        return list(self._diagnostics.get(uri, []))

    def close(self):
        if self.closed:
            return
        self.closed = True
        try:
            self._send({'jsonrpc': '2.0', 'id': 999999, 'method': 'shutdown', 'params': None})
            self._send({'jsonrpc': '2.0', 'method': 'exit', 'params': None})
        except Exception:
            pass
        try:
            self.proc.terminate()
            self.proc.wait(timeout=1.5)
        except Exception:
            try:
                self.proc.kill()
            except Exception:
                pass
        for stream in (self.proc.stdin, self.proc.stdout):
            if stream:
                try:
                    stream.close()
                except Exception:
                    pass


# ---- Built-in Zero-Dependency Semantic Analyzer Fallback ----

IDENT_RE = re.compile(r'[A-Za-z_][A-Za-z0-9_]*')
JS_DEF_RE = re.compile(
    r'^\s*(?:export\s+)?(?:default\s+)?(?:async\s+)?'
    r'(?:function\s+([A-Za-z_$][\w$]*)|class\s+([A-Za-z_$][\w$]*)|(?:const|let|var)\s+([A-Za-z_$][\w$]*)\s*=)',
    re.M,
)


def _word_at(text: str, line_1: int, col_1: int) -> str:
    lines = text.splitlines()
    if not 1 <= line_1 <= len(lines):
        return ''
    row = lines[line_1 - 1]
    idx = max(0, min(len(row), col_1 - 1))
    for m in IDENT_RE.finditer(row):
        if m.start() <= idx <= m.end():
            return m.group(0)
    return ''


def _iter_project_code_files(root: Path, exts: set[str], limit=300):
    found = []
    for cur, dirs, filenames in os.walk(root):
        dirs[:] = sorted(d for d in dirs if d.lower() not in SKIP and not secret_name(d))
        for fname in sorted(filenames):
            if secret_name(fname):
                continue
            p = Path(cur) / fname
            if p.suffix.lower() in exts and not p.is_symlink():
                found.append(p)
                if len(found) >= limit:
                    return found
    return found


def _python_diagnostics(target: Path, text: str):
    diags = []
    try:
        compile(text, str(target.name), 'exec', dont_inherit=True)
    except SyntaxError as exc:
        diags.append({
            'line': max(1, int(exc.lineno or 1)),
            'character': max(1, int(exc.offset or 1)),
            'severity': 'error',
            'code': 'SyntaxError',
            'source': 'python-compile',
            'message': redact(str(exc.msg or exc))[:400],
        })
    ruff_bin = bundled_ruff() or shutil.which('ruff')
    if ruff_bin and not diags:
        try:
            proc = subprocess.run(
                [ruff_bin, 'check', '--isolated', '--no-cache', '--output-format', 'json',
                 '--stdin-filename', target.name, '-'],
                input=text.encode('utf-8'),
                capture_output=True,
                timeout=3,
            )
            if proc.returncode in (0, 1) and proc.stdout:
                for item in json.loads(proc.stdout.decode('utf-8', errors='replace'))[:50]:
                    loc = item.get('location') or {}
                    diags.append({
                        'line': max(1, int(loc.get('row', 1))),
                        'character': max(1, int(loc.get('column', 1))),
                        'severity': 'warning',
                        'code': item.get('code') or 'ruff',
                        'source': 'ruff',
                        'message': redact(str(item.get('message', '')))[:400],
                    })
        except Exception:
            pass
    return diags


def _js_diagnostics(target: Path, text: str):
    node = shutil.which('node')
    if not node or target.suffix.lower() in ('.ts', '.tsx', '.jsx'):
        return []
    try:
        proc = subprocess.run(
            [node, '--check'],
            input=text.encode('utf-8'),
            capture_output=True,
            timeout=3,
        )
        if proc.returncode == 0:
            return []
        err = proc.stderr.decode('utf-8', errors='replace')
        loc = re.search(r':(\d+)', err)
        msg = re.search(r'SyntaxError:\s*([^\n]+)', err)
        return [{
            'line': int(loc.group(1)) if loc else 1,
            'character': 1,
            'severity': 'error',
            'code': 'SyntaxError',
            'source': 'node-check',
            'message': redact(msg.group(1) if msg else err.splitlines()[-1])[:400],
        }]
    except Exception:
        return []


def _python_ast_symbols(text: str, rel_path: str):
    try:
        tree = ast.parse(text)
    except SyntaxError:
        return []
    out = []

    def visit(node, container=''):
        for child in ast.iter_child_nodes(node):
            if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)):
                args_str = ast.unparse(child.args) if hasattr(ast, 'unparse') else '...'
                ret = (' -> ' + ast.unparse(child.returns)) if getattr(child, 'returns', None) and hasattr(ast, 'unparse') else ''
                sig = f"{'async ' if isinstance(child, ast.AsyncFunctionDef) else ''}def {child.name}({args_str}){ret}"
                out.append({
                    'name': child.name,
                    'kind': 'method' if container else 'function',
                    'container': container,
                    'path': rel_path,
                    'line': child.lineno,
                    'character': child.col_offset + 1,
                    'signature': sig,
                    'doc': (ast.get_docstring(child) or '')[:400],
                })
            elif isinstance(child, ast.ClassDef):
                bases = ', '.join(ast.unparse(b) for b in child.bases) if hasattr(ast, 'unparse') and child.bases else ''
                sig = f'class {child.name}({bases})' if bases else f'class {child.name}'
                out.append({
                    'name': child.name,
                    'kind': 'class',
                    'container': container,
                    'path': rel_path,
                    'line': child.lineno,
                    'character': child.col_offset + 1,
                    'signature': sig,
                    'doc': (ast.get_docstring(child) or '')[:400],
                })
                visit(child, child.name)
            elif not container and isinstance(child, ast.Assign):
                for tgt in child.targets:
                    if isinstance(tgt, ast.Name) and tgt.id.isupper():
                        out.append({
                            'name': tgt.id,
                            'kind': 'constant',
                            'container': '',
                            'path': rel_path,
                            'line': child.lineno,
                            'character': child.col_offset + 1,
                            'signature': f'{tgt.id} = ...',
                            'doc': '',
                        })

    visit(tree)
    return out


def _js_symbols(text: str, rel_path: str):
    out = []
    for idx, line in enumerate(text.splitlines(), 1):
        m = JS_DEF_RE.match(line)
        if not m:
            continue
        name = m.group(1) or m.group(2) or m.group(3)
        kind = 'function' if m.group(1) else 'class' if m.group(2) else 'variable'
        out.append({
            'name': name,
            'kind': kind,
            'container': '',
            'path': rel_path,
            'line': idx,
            'character': max(1, line.find(name) + 1),
            'signature': line.strip()[:160],
            'doc': '',
        })
    return out


class LSPService:
    """Manages per-(project, language) stdio LSP sessions with built-in AST fallback."""

    def __init__(self, router, data_dir):
        self.router = router
        self.files = router.files
        self.config_path = Path(data_dir) / 'agent' / 'lsp-config.json'
        self.lock = threading.RLock()
        self.sessions: dict[tuple[str, str], LSPConnection] = {}

    def close(self):
        with self.lock:
            for conn in list(self.sessions.values()):
                conn.close()
            self.sessions.clear()

    def load_config(self):
        try:
            data = json.loads(self.config_path.read_text(encoding='utf-8'))
            return data if isinstance(data, dict) else {}
        except (FileNotFoundError, OSError, ValueError):
            return {}

    def save_config(self, body):
        servers = body.get('servers') if isinstance(body, dict) else None
        if not isinstance(servers, dict):
            raise APIError('LSP 서버 설정은 언어별 명령 객체여야 합니다.')
        cleaned = {}
        allowed_langs = set(DEFAULT_SERVERS.keys())
        for lang, argv in servers.items():
            if lang not in allowed_langs:
                raise APIError('지원하지 않는 LSP 언어입니다: ' + str(lang))
            if argv in (None, [], ''):
                continue
            if not isinstance(argv, list) or not 1 <= len(argv) <= 16 or not all(isinstance(a, str) and a.strip() and len(a) <= 260 for a in argv):
                raise APIError(f'{lang} LSP 명령은 문자열 배열(argv)이어야 합니다.')
            cleaned[lang] = [a.strip() for a in argv]
        with self.lock:
            self.config_path.parent.mkdir(parents=True, exist_ok=True)
            private_write(self.config_path, json.dumps({'servers': cleaned}, ensure_ascii=False, indent=2).encode('utf-8'))
            # Close existing sessions so new server config takes effect
            for conn in list(self.sessions.values()):
                conn.close()
            self.sessions.clear()
        return self.status()

    def _resolve_command(self, language: str):
        cfg = self.load_config().get('servers', {})
        if language in cfg and cfg[language]:
            argv = cfg[language]
            exe = argv[0]
            if os.path.isabs(exe) and Path(exe).is_file():
                return argv
            found = shutil.which(exe)
            if found:
                return [found, *argv[1:]]
        for candidate in DEFAULT_SERVERS.get(language, []):
            found = shutil.which(candidate[0])
            if found:
                return [found, *candidate[1:]]
        return None

    def status(self, project_id=None):
        cfg = self.load_config().get('servers', {})
        languages = {}
        for lang in ('python', 'typescript', 'javascript', 'go', 'rust', 'c', 'cpp'):
            cmd = self._resolve_command(lang)
            languages[lang] = {
                'lsp_available': cmd is not None,
                'command': cmd,
                'configured': cfg.get(lang),
                'fallback_available': lang in ('python', 'javascript', 'typescript'),
                'active': bool(project_id and (project_id, lang) in self.sessions and self.sessions[(project_id, lang)].alive()),
            }
        with self.lock:
            active_sessions = [
                {'project_id': pid, 'language': lang, 'server': conn.server_name}
                for (pid, lang), conn in self.sessions.items()
                if conn.alive() and (not project_id or pid == project_id)
            ]
        return {'languages': languages, 'active_sessions': active_sessions, 'custom_servers': cfg}

    def _session(self, project_id: str, language: str):
        cmd = self._resolve_command(language)
        if not cmd:
            return None
        key = (project_id, language)
        with self.lock:
            # Reap idle sessions > 10 minutes
            now_mono = time.monotonic()
            for k, existing in list(self.sessions.items()):
                if not existing.alive() or now_mono - existing.last_used > 600:
                    existing.close()
                    self.sessions.pop(k, None)
            conn = self.sessions.get(key)
            if conn and conn.alive():
                return conn
            root = Path(self.router.projects.get(project_id)['root']).resolve()
            try:
                conn = LSPConnection(root, language, cmd)
                self.sessions[key] = conn
                return conn
            except Exception:
                return None

    def _read_code_file(self, project_id: str, path: str):
        target = self.files.path(project_id, path)
        if not target.is_file():
            raise APIError('파일을 찾을 수 없습니다: ' + path, 404)
        raw = target.read_bytes()
        if len(raw) > MAX_FILE or b'\0' in raw:
            raise APIError('텍스트 소스 파일만 분석할 수 있습니다.')
        text = raw.decode('utf-8-sig', errors='replace').replace('\r\n', '\n')
        root = Path(self.router.projects.get(project_id)['root']).resolve()
        rel = target.relative_to(root).as_posix()
        lang = EXT_LANGUAGE.get(target.suffix.lower())
        return root, target, rel, text, lang

    @staticmethod
    def _format_lsp_diag(item):
        rng = (item.get('range') or {}).get('start') or {}
        return {
            'line': int(rng.get('line', 0)) + 1,
            'character': int(rng.get('character', 0)) + 1,
            'severity': SEVERITY_MAP.get(item.get('severity', 1), 'warning'),
            'code': str(item.get('code', '')) if item.get('code') is not None else '',
            'source': str(item.get('source', 'lsp')),
            'message': redact(str(item.get('message', '')))[:400],
        }

    def _format_locations(self, root: Path, raw):
        if not raw:
            return []
        items = raw if isinstance(raw, list) else [raw]
        locs = []
        for item in items[:50]:
            uri = item.get('uri') or item.get('targetUri')
            rng = item.get('range') or item.get('targetSelectionRange') or item.get('targetRange') or {}
            start = rng.get('start') or {}
            p = uri_to_path(uri) if uri else None
            if not p:
                continue
            try:
                rel = p.resolve().relative_to(root).as_posix()
            except ValueError:
                continue
            line_no = int(start.get('line', 0)) + 1
            col_no = int(start.get('character', 0)) + 1
            excerpt = ''
            try:
                file_lines = p.read_text(encoding='utf-8', errors='replace').splitlines()
                if 1 <= line_no <= len(file_lines):
                    excerpt = redact(file_lines[line_no - 1].strip())[:200]
            except OSError:
                pass
            locs.append({'path': rel, 'line': line_no, 'character': col_no, 'excerpt': excerpt})
        return locs

    def diagnostics(self, project_id: str, path: str, *, quick=False):
        root, target, rel, text, lang = self._read_code_file(project_id, path)
        if not lang:
            return {'path': rel, 'language': None, 'engine': 'none', 'diagnostics': []}
        conn = self._session(project_id, lang)
        if conn:
            try:
                raw = conn.diagnostics(target, text, wait_seconds=0.8 if quick else 1.5)
                return {
                    'path': rel, 'language': lang, 'engine': f'lsp:{conn.server_name}',
                    'diagnostics': [self._format_lsp_diag(d) for d in raw[:50]],
                }
            except Exception:
                pass
        if lang == 'python':
            diags = _python_diagnostics(target, text)
        elif lang in ('javascript', 'typescript'):
            diags = _js_diagnostics(target, text)
        else:
            diags = []
        return {'path': rel, 'language': lang, 'engine': 'builtin-ast', 'diagnostics': diags}

    def quick_post_edit_diagnostics(self, project_id: str, path: str):
        """Fast, non-fatal diagnostic summary attached after write_file / apply_patch."""
        try:
            suffix = Path(path).suffix.lower()
            if suffix not in EXT_LANGUAGE:
                return None
            res = self.diagnostics(project_id, path, quick=True)
            diags = res.get('diagnostics') or []
            return {'engine': res['engine'], 'count': len(diags), 'items': diags[:15]}
        except Exception:
            return None

    def definition(self, project_id: str, path: str, line: int, character: int):
        root, target, rel, text, lang = self._read_code_file(project_id, path)
        line = max(1, int(line))
        character = max(1, int(character))
        conn = self._session(project_id, lang) if lang else None
        if conn:
            try:
                uri, _ = conn.sync_document(target, text)
                res = conn.request('textDocument/definition', {
                    'textDocument': {'uri': uri},
                    'position': {'line': line - 1, 'character': character - 1},
                })
                return {'path': rel, 'engine': f'lsp:{conn.server_name}', 'definitions': self._format_locations(root, res)}
            except Exception:
                pass
        # Built-in AST/regex fallback
        symbol = _word_at(text, line, character)
        if not symbol:
            return {'path': rel, 'engine': 'builtin-ast', 'symbol': '', 'definitions': []}
        defs = self._builtin_find_definitions(root, lang, symbol, preferred=rel)
        return {'path': rel, 'engine': 'builtin-ast', 'symbol': symbol, 'definitions': defs}

    def references(self, project_id: str, path: str, line: int, character: int, include_declaration=True):
        root, target, rel, text, lang = self._read_code_file(project_id, path)
        line = max(1, int(line))
        character = max(1, int(character))
        conn = self._session(project_id, lang) if lang else None
        if conn:
            try:
                uri, _ = conn.sync_document(target, text)
                res = conn.request('textDocument/references', {
                    'textDocument': {'uri': uri},
                    'position': {'line': line - 1, 'character': character - 1},
                    'context': {'includeDeclaration': bool(include_declaration)},
                })
                return {'path': rel, 'engine': f'lsp:{conn.server_name}', 'references': self._format_locations(root, res)}
            except Exception:
                pass
        symbol = _word_at(text, line, character)
        if not symbol:
            return {'path': rel, 'engine': 'builtin-ast', 'symbol': '', 'references': []}
        exts = {ext for ext, l in EXT_LANGUAGE.items() if l == lang} or {target.suffix.lower()}
        pattern = re.compile(r'\b' + re.escape(symbol) + r'\b')
        refs = []
        for candidate in _iter_project_code_files(root, exts):
            try:
                c_text = candidate.read_text(encoding='utf-8', errors='replace')
            except OSError:
                continue
            c_rel = candidate.relative_to(root).as_posix()
            for lno, row in enumerate(c_text.splitlines(), 1):
                m = pattern.search(row)
                if m:
                    refs.append({
                        'path': c_rel, 'line': lno, 'character': m.start() + 1,
                        'excerpt': redact(row.strip())[:200],
                    })
                    if len(refs) >= 80:
                        return {'path': rel, 'engine': 'builtin-ast', 'symbol': symbol, 'references': refs}
        return {'path': rel, 'engine': 'builtin-ast', 'symbol': symbol, 'references': refs}

    def hover(self, project_id: str, path: str, line: int, character: int):
        root, target, rel, text, lang = self._read_code_file(project_id, path)
        line = max(1, int(line))
        character = max(1, int(character))
        conn = self._session(project_id, lang) if lang else None
        if conn:
            try:
                uri, _ = conn.sync_document(target, text)
                res = conn.request('textDocument/hover', {
                    'textDocument': {'uri': uri},
                    'position': {'line': line - 1, 'character': character - 1},
                })
                contents = ''
                if isinstance(res, dict) and res.get('contents'):
                    raw = res['contents']
                    if isinstance(raw, str):
                        contents = raw
                    elif isinstance(raw, dict):
                        contents = raw.get('value', '')
                    elif isinstance(raw, list):
                        contents = '\n\n'.join(c.get('value', '') if isinstance(c, dict) else str(c) for c in raw)
                return {'path': rel, 'engine': f'lsp:{conn.server_name}', 'hover': redact(contents)[:4000]}
            except Exception:
                pass
        symbol = _word_at(text, line, character)
        if not symbol:
            return {'path': rel, 'engine': 'builtin-ast', 'symbol': '', 'hover': ''}
        defs = self._builtin_find_definitions(root, lang, symbol, preferred=rel, include_meta=True)
        if not defs:
            return {'path': rel, 'engine': 'builtin-ast', 'symbol': symbol, 'hover': ''}
        first = defs[0]
        parts = [f"``` {lang or ''}\n{first.get('signature') or first.get('excerpt', '')}\n```"]
        if first.get('doc'):
            parts.append(first['doc'])
        parts.append(f"Defined at `{first['path']}:{first['line']}`")
        return {'path': rel, 'engine': 'builtin-ast', 'symbol': symbol, 'hover': '\n\n'.join(parts)}

    def symbols(self, project_id: str, path: str = '', query: str = ''):
        root = Path(self.router.projects.get(project_id)['root']).resolve()
        if path:
            _, target, rel, text, lang = self._read_code_file(project_id, path)
            conn = self._session(project_id, lang) if lang else None
            if conn:
                try:
                    uri, _ = conn.sync_document(target, text)
                    res = conn.request('textDocument/documentSymbol', {'textDocument': {'uri': uri}})
                    flat = self._flatten_doc_symbols(res or [], rel)
                    return {'path': rel, 'engine': f'lsp:{conn.server_name}', 'symbols': flat[:120]}
                except Exception:
                    pass
            syms = _python_ast_symbols(text, rel) if lang == 'python' else _js_symbols(text, rel)
            return {'path': rel, 'engine': 'builtin-ast', 'symbols': syms[:120]}

        # Workspace symbol search
        q = (query or '').strip().lower()
        found = []
        for candidate in _iter_project_code_files(root, {'.py', '.js', '.jsx', '.ts', '.tsx'}, limit=200):
            try:
                text = candidate.read_text(encoding='utf-8', errors='replace')
            except OSError:
                continue
            rel = candidate.relative_to(root).as_posix()
            lang = EXT_LANGUAGE.get(candidate.suffix.lower())
            syms = _python_ast_symbols(text, rel) if lang == 'python' else _js_symbols(text, rel)
            for s in syms:
                if not q or q in s['name'].lower():
                    found.append(s)
                    if len(found) >= 80:
                        return {'query': query, 'engine': 'builtin-ast', 'symbols': found}
        return {'query': query, 'engine': 'builtin-ast', 'symbols': found}

    def _flatten_doc_symbols(self, items, rel, container=''):
        out = []
        for item in items:
            if not isinstance(item, dict):
                continue
            rng = item.get('selectionRange') or item.get('range') or (item.get('location') or {}).get('range') or {}
            start = rng.get('start') or {}
            out.append({
                'name': item.get('name', ''),
                'kind': SYMBOL_KIND_MAP.get(item.get('kind', 12), 'symbol'),
                'container': item.get('containerName') or container,
                'path': rel,
                'line': int(start.get('line', 0)) + 1,
                'character': int(start.get('character', 0)) + 1,
                'detail': item.get('detail', ''),
            })
            if item.get('children'):
                out.extend(self._flatten_doc_symbols(item['children'], rel, item.get('name', '')))
        return out

    def _builtin_find_definitions(self, root: Path, lang, symbol: str, *, preferred='', include_meta=False):
        exts = {'.py', '.pyi'} if lang == 'python' else {'.js', '.jsx', '.ts', '.tsx', '.mjs', '.cjs'}
        matches = []
        for candidate in _iter_project_code_files(root, exts, limit=250):
            try:
                text = candidate.read_text(encoding='utf-8', errors='replace')
            except OSError:
                continue
            if symbol not in text:
                continue
            rel = candidate.relative_to(root).as_posix()
            syms = _python_ast_symbols(text, rel) if lang == 'python' else _js_symbols(text, rel)
            for s in syms:
                if s['name'] == symbol:
                    entry = {
                        'path': rel, 'line': s['line'], 'character': s['character'],
                        'excerpt': s.get('signature', ''),
                    }
                    if include_meta:
                        entry['signature'] = s.get('signature', '')
                        entry['doc'] = s.get('doc', '')
                    matches.append(entry)
        matches.sort(key=lambda m: (0 if m['path'] == preferred else 1, m['path'], m['line']))
        return matches[:20]

    def execute_tool(self, name, args, run):
        pid = run['project_id']
        if name == 'lsp_diagnostics':
            return self.diagnostics(pid, args['path'])
        if name == 'lsp_definition':
            return self.definition(pid, args['path'], args['line'], args['character'])
        if name == 'lsp_references':
            return self.references(pid, args['path'], args['line'], args['character'], args.get('include_declaration', True))
        if name == 'lsp_hover':
            return self.hover(pid, args['path'], args['line'], args['character'])
        if name == 'lsp_symbols':
            return self.symbols(pid, args.get('path', ''), args.get('query', ''))
        raise APIError('알 수 없는 LSP 도구입니다: ' + name)
