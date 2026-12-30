"""Read-only linked folder access (zero-upload browser File System Access bridge + read-only server directory mount).

Allows users to grant live read access to an entire folder and all its subfolders without uploading files:
- Browser mode ('browser'): The browser holds a read-only FileSystemDirectoryHandle (via showDirectoryPicker)
  and fulfills on-demand list/glob/search/read tool requests over a lightweight SSE -> POST bridge.
- Server mode ('server'): Directly reads an existing directory on the host machine (read-only) with
  strict path confinement, secret-file filtering, and redaction.
"""
from collections import deque
import json
import os
from pathlib import Path
import re
import threading
import time
from uuid import uuid4

from provider import APIError
from .files import MAX_FILE, SKIP, redact, secret_name
from .store import now

SKIP_NAMES = SKIP | {'.ds_store'}
BRIDGE_TIMEOUT_SECONDS = 45.0
BRIDGE_STALE_SECONDS = 65.0
MAX_READ_CHARS = 32000
MAX_SEARCH_FILE_BYTES = 2_000_000

DDL = '''
CREATE TABLE IF NOT EXISTS linked_folder_config(
    id INTEGER PRIMARY KEY CHECK(id = 1),
    mode TEXT NOT NULL,
    name TEXT NOT NULL,
    root TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
'''

_S = {'type': 'string'}
_I = {'type': 'integer'}
_H = {'type': ['string', 'null']}


def _fn(name, description, properties):
    return {
        'type': 'function',
        'name': name,
        'description': description,
        'strict': True,
        'parameters': {
            'type': 'object',
            'properties': properties,
            'required': list(properties),
            'additionalProperties': False,
        },
    }


LINKED_FOLDER_TOOLS = [
    _fn(
        'linked_folder_list',
        'List files and nested subfolders inside the user-connected read-only folder (live access, not uploaded). '
        'Pass path="." for the root or a relative subfolder path. Pass cursor=null initially, or next_cursor for more pages.',
        {'path': _S, 'cursor': _H},
    ),
    _fn(
        'linked_folder_glob',
        'Find relative file paths matching a glob pattern across the connected folder and all nested subfolders. '
        'Use "**" to span subdirectories (e.g. "**/*.py", "docs/**/*.md").',
        {'path': _S, 'glob': _S, 'limit': {'type': 'integer', 'minimum': 1, 'maximum': 500}},
    ),
    _fn(
        'linked_folder_search',
        'Search UTF-8 text files inside the connected folder and all subfolders using a regex pattern. '
        'Returns matching lines with relative paths, line numbers, and optional context lines.',
        {
            'path': _S,
            'glob': _S,
            'pattern': _S,
            'context': {'type': 'integer', 'minimum': 0, 'maximum': 10},
            'limit': {'type': 'integer', 'minimum': 1, 'maximum': 200},
        },
    ),
    _fn(
        'linked_folder_read',
        'Read a UTF-8 file directly from the connected read-only folder (including any nested subfolder) without uploading. '
        'offset is a 1-based line number; limit is max lines (1..2000).',
        {
            'path': _S,
            'offset': {'type': 'integer', 'minimum': 1},
            'limit': {'type': 'integer', 'minimum': 1, 'maximum': 2000},
        },
    ),
]


def _glob_to_regex(pattern):
    """Convert a POSIX glob (supporting **, *, ?) into a compiled case-insensitive regex."""
    pattern = (pattern or '**').replace('\\', '/').lstrip('/')
    if pattern in ('', '*', '**'):
        return re.compile('.*')
    i, n = 0, len(pattern)
    out = ['^']
    while i < n:
        ch = pattern[i]
        if ch == '*':
            if i + 1 < n and pattern[i + 1] == '*':
                if i + 2 < n and pattern[i + 2] == '/':
                    out.append('(?:.*/)?')
                    i += 3
                    continue
                out.append('.*')
                i += 2
                continue
            out.append('[^/]*')
            i += 1
        elif ch == '?':
            out.append('[^/]')
            i += 1
        else:
            out.append(re.escape(ch))
            i += 1
    out.append('$')
    return re.compile(''.join(out))


def _clean_rel_path(value, *, allow_root=False):
    if not isinstance(value, str) or len(value) > 4096 or '\0' in value:
        raise APIError('연결 폴더 내 경로를 확인하세요.')
    raw = value.strip().replace('\\', '/')
    if raw in ('', '.', './'):
        if allow_root:
            return '.'
        raise APIError('읽을 파일 경로를 지정하세요.')
    if raw.startswith('/') or re.match(r'^[A-Za-z]:', raw):
        raise APIError('연결 폴더 기준의 상대 경로를 사용하세요.', 403)
    parts = [p for p in raw.split('/') if p and p != '.']
    if not parts:
        if allow_root:
            return '.'
        raise APIError('읽을 파일 경로를 지정하세요.')
    if any(p == '..' for p in parts):
        raise APIError('연결 폴더 밖의 경로에는 접근할 수 없습니다.', 403)
    if any(p.lower() == '.git' or secret_name(p) for p in parts):
        raise APIError('인증·비밀 파일은 읽을 수 없습니다.', 403)
    return '/'.join(parts)


def _redact_value(value):
    if isinstance(value, str):
        return redact(value)
    if isinstance(value, list):
        return [_redact_value(item) for item in value]
    if isinstance(value, dict):
        return {k: _redact_value(v) for k, v in value.items()}
    return value


class LinkedFolderService:
    """Thread-safe manager for live browser folder bridges and read-only server folder mounts."""

    def __init__(self, store, data_dir, app_root):
        self.store = store
        self.private = Path(data_dir).resolve()
        self.app_root = Path(app_root).resolve()
        self.lock = threading.RLock()
        self._bridge = None  # {'session_id', 'name', 'connected_at', 'last_seen', 'queue', 'wake', 'pending'}
        with self.store.connect() as db:
            db.executescript(DDL)

    def _server_row(self):
        with self.store.connect() as db:
            row = db.execute('SELECT mode, name, root, updated_at FROM linked_folder_config WHERE id = 1').fetchone()
        return dict(row) if row else None

    def _bridge_alive(self, bridge):
        if not bridge:
            return False
        return (time.monotonic() - bridge['last_seen']) <= BRIDGE_STALE_SECONDS

    def status(self):
        with self.lock:
            if self._bridge and self._bridge_alive(self._bridge):
                return {
                    'connected': True,
                    'mode': 'browser',
                    'name': self._bridge['name'],
                    'root': '',
                    'online': True,
                    'session_id': self._bridge['session_id'],
                    'updated_at': self._bridge['connected_at'],
                }
            if self._bridge and not self._bridge_alive(self._bridge):
                self._fail_all_pending(self._bridge, '브라우저 폴더 실시간 연결 시간이 초과되었습니다. 상단 폴더 버튼에서 재연결하세요.')
                self._bridge = None
            row = self._server_row()
            if row and row.get('mode') == 'server':
                exists = Path(row['root']).is_dir()
                return {
                    'connected': exists,
                    'mode': 'server',
                    'name': row['name'],
                    'root': row['root'],
                    'online': exists,
                    'session_id': None,
                    'updated_at': row['updated_at'],
                }
            return {
                'connected': False,
                'mode': None,
                'name': '',
                'root': '',
                'online': False,
                'session_id': None,
                'updated_at': None,
            }

    def is_available(self):
        return bool(self.status()['connected'])

    def context_note(self):
        st = self.status()
        if not st['connected']:
            return ''
        source = (
            "user's local computer folder via live read-only browser access (NOT uploaded)"
            if st['mode'] == 'browser'
            else f"read-only linked host folder ({st['root']})"
        )
        return (
            f"\nConnected Read-Only Folder: \"{st['name']}\" ({source}).\n"
            "All files and nested subfolders inside this connected folder can be read on demand using "
            "`linked_folder_list`, `linked_folder_glob`, `linked_folder_search`, and `linked_folder_read`.\n"
            "This folder is strictly read-only; never attempt to edit files in it. When the user refers to "
            "their connected/linked folder or asks to inspect files from it, start with `linked_folder_list` or `linked_folder_glob`."
        )

    @staticmethod
    def _fail_all_pending(bridge, message):
        for pending in list(bridge['pending'].values()):
            pending['error'] = message
            pending['event'].set()
        bridge['pending'].clear()
        bridge['queue'].clear()
        bridge['wake'].set()

    def connect(self, body):
        if not isinstance(body, dict):
            raise APIError('폴더 연결 요청 형식을 확인하세요.')
        mode = body.get('mode')
        if mode == 'browser':
            session_id = (body.get('session_id') or '').strip() if isinstance(body.get('session_id'), str) else ''
            name = (body.get('name') or '').strip() if isinstance(body.get('name'), str) else ''
            if not session_id or len(session_id) > 128:
                raise APIError('브라우저 세션 ID를 확인하세요.')
            if not name or len(name) > 240:
                raise APIError('연결할 폴더 이름을 확인하세요.')
            with self.lock:
                # Clear any server-mode mount so active source is unambiguous.
                with self.store.connect() as db:
                    db.execute('DELETE FROM linked_folder_config WHERE id = 1')
                if self._bridge and self._bridge['session_id'] == session_id:
                    self._bridge['name'] = redact(name)
                    self._bridge['last_seen'] = time.monotonic()
                else:
                    if self._bridge:
                        self._fail_all_pending(self._bridge, '다른 폴더 세션으로 전환되었습니다.')
                    self._bridge = {
                        'session_id': session_id,
                        'name': redact(name),
                        'connected_at': now(),
                        'last_seen': time.monotonic(),
                        'queue': deque(),
                        'wake': threading.Event(),
                        'pending': {},
                    }
            return self.status()

        if mode == 'server':
            raw_root = (body.get('root') or '').strip() if isinstance(body.get('root'), str) else ''
            if not raw_root or len(raw_root) > 4096 or '\0' in raw_root:
                raise APIError('연결할 서버 폴더의 절대 경로를 입력하세요.')
            path = Path(raw_root).expanduser().resolve()
            if path == self.private or self.private.is_relative_to(path) or path.is_relative_to(self.private):
                raise APIError('앱의 데이터·키 저장 폴더는 연결할 수 없습니다.', 403)
            if path == self.app_root or self.app_root.is_relative_to(path) or path.is_relative_to(self.app_root):
                raise APIError('앱 자체 설치 폴더는 연결할 수 없습니다.', 403)
            if not path.exists() or not path.is_dir():
                raise APIError('존재하는 디렉터리 경로를 입력하세요.', 404)
            name = (body.get('name') or '').strip() if isinstance(body.get('name'), str) else ''
            display = redact(name or path.name or str(path))[:240]
            with self.lock:
                if self._bridge:
                    self._fail_all_pending(self._bridge, '서버 폴더 연결로 전환되었습니다.')
                    self._bridge = None
                with self.store.connect() as db:
                    db.execute(
                        'INSERT OR REPLACE INTO linked_folder_config(id, mode, name, root, updated_at) VALUES(1,?,?,?,?)',
                        ('server', display, str(path), now()),
                    )
            return self.status()

        raise APIError('지원하지 않는 폴더 연결 방식입니다. (browser 또는 server)')

    def disconnect(self, body=None):
        session_id = body.get('session_id') if isinstance(body, dict) else None
        with self.lock:
            if session_id:
                if self._bridge and self._bridge['session_id'] == session_id:
                    self._fail_all_pending(self._bridge, '사용자가 폴더 연결을 해제했습니다.')
                    self._bridge = None
                return self.status()
            if self._bridge:
                self._fail_all_pending(self._bridge, '사용자가 폴더 연결을 해제했습니다.')
                self._bridge = None
            with self.store.connect() as db:
                db.execute('DELETE FROM linked_folder_config WHERE id = 1')
            return self.status()

    def poll_requests(self, session_id, wait_seconds=0.25):
        """Called by the SSE stream handler to drain queued tool requests for a browser tab."""
        with self.lock:
            bridge = self._bridge
            if not bridge or bridge['session_id'] != session_id:
                return None, False
            bridge['last_seen'] = time.monotonic()
            if bridge['queue']:
                items = list(bridge['queue'])
                bridge['queue'].clear()
                return items, True
            wake = bridge['wake']
            wake.clear()
        wake.wait(wait_seconds)
        with self.lock:
            bridge = self._bridge
            if not bridge or bridge['session_id'] != session_id:
                return None, False
            bridge['last_seen'] = time.monotonic()
            items = list(bridge['queue'])
            bridge['queue'].clear()
            return items, True

    def respond(self, body):
        if not isinstance(body, dict):
            raise APIError('브라우저 폴더 응답 형식을 확인하세요.')
        session_id = body.get('session_id')
        req_id = body.get('req_id')
        ok = bool(body.get('ok', False))
        with self.lock:
            bridge = self._bridge
            if not bridge or bridge['session_id'] != session_id:
                raise APIError('유효하지 않거나 만료된 폴더 연결 세션입니다.', 404)
            bridge['last_seen'] = time.monotonic()
            pending = bridge['pending'].get(req_id)
            if not pending:
                return {'ok': True, 'ignored': True}
            if ok:
                pending['result'] = body.get('result')
            else:
                pending['error'] = str(body.get('error') or '브라우저에서 폴더를 읽지 못했습니다.')[:1000]
            pending['event'].set()
            return {'ok': True}

    def browse(self, body):
        """UI helper to browse/preview server-linked folders."""
        if not isinstance(body, dict):
            raise APIError('요청 형식을 확인하세요.')
        st = self.status()
        if not st['connected'] or st['mode'] != 'server':
            raise APIError('연결된 서버 폴더가 없습니다.', 404)
        op = body.get('op', 'list')
        if op == 'list':
            return self._execute_server('linked_folder_list', {
                'path': body.get('path', '.'),
                'cursor': body.get('cursor'),
            })
        if op == 'read':
            return self._execute_server('linked_folder_read', {
                'path': body.get('path', ''),
                'offset': int(body.get('offset', 1)),
                'limit': int(body.get('limit', 400)),
            })
        raise APIError('지원하지 않는 탐색 작업입니다.')

    def execute(self, name, args, cancelled=None):
        st = self.status()
        if not st['connected']:
            raise APIError('연결된 폴더가 없습니다. 상단의 폴더 연결 버튼에서 폴더를 연결하세요.', 404)
        # Validate relative path before hitting either server FS or browser bridge.
        allow_root = name in ('linked_folder_list', 'linked_folder_glob', 'linked_folder_search')
        clean_args = dict(args)
        clean_args['path'] = _clean_rel_path(args.get('path', '.'), allow_root=allow_root)
        if st['mode'] == 'server':
            return self._execute_server(name, clean_args, cancelled=cancelled)
        return self._execute_browser(name, clean_args, cancelled=cancelled)

    def _execute_browser(self, name, args, cancelled=None):
        op_map = {
            'linked_folder_list': 'list',
            'linked_folder_glob': 'glob',
            'linked_folder_search': 'search',
            'linked_folder_read': 'read',
        }
        op = op_map.get(name)
        if not op:
            raise APIError('알 수 없는 연결 폴더 도구입니다: ' + name)
        req_id = str(uuid4())
        done = threading.Event()
        pending = {'event': done, 'result': None, 'error': None}
        with self.lock:
            bridge = self._bridge
            if not bridge or not self._bridge_alive(bridge):
                raise APIError('브라우저의 폴더 실시간 연결이 끊어졌습니다. 브라우저 상단 폴더 버튼에서 재연결해 주세요.', 503)
            bridge['pending'][req_id] = pending
            bridge['queue'].append({'req_id': req_id, 'op': op, 'args': args})
            bridge['wake'].set()
            session_id = bridge['session_id']

        deadline = time.monotonic() + BRIDGE_TIMEOUT_SECONDS
        try:
            while not done.wait(0.15):
                if cancelled and cancelled():
                    from .transport import Cancelled
                    raise Cancelled()
                if time.monotonic() >= deadline:
                    raise APIError(
                        '브라우저에서 연결된 폴더 응답 시간이 초과되었습니다. '
                        '브라우저 탭이 열려 있고 폴더 읽기 권한이 유지되는지 확인해 주세요.',
                        504,
                    )
            if pending['error']:
                raise APIError(redact(pending['error']))
            result = pending['result']
            if not isinstance(result, dict):
                raise APIError('브라우저 폴더 응답 형식이 올바르지 않습니다.')
            return _redact_value(result)
        finally:
            with self.lock:
                if self._bridge and self._bridge['session_id'] == session_id:
                    self._bridge['pending'].pop(req_id, None)

    def _server_resolve(self, root, rel_path, *, directory=False):
        root = Path(root).resolve()
        candidate = root if rel_path == '.' else (root / rel_path).resolve()
        if not candidate.is_relative_to(root):
            raise APIError('연결 폴더 밖의 경로에는 접근할 수 없습니다.', 403)
        if not directory and candidate == root:
            raise APIError('파일 경로를 지정하세요.')
        rel = candidate.relative_to(root)
        if any(part.lower() == '.git' or secret_name(part) for part in rel.parts):
            raise APIError('인증·비밀 파일은 읽을 수 없습니다.', 403)
        return root, candidate

    def _walk_server(self, root, base, cancelled=None):
        """Yield (relative_posix_path, Path, is_dir, size) recursively, skipping ignored/secret entries."""
        def _walk(folder, depth):
            if depth > 64:
                return
            if cancelled and cancelled():
                from .transport import Cancelled
                raise Cancelled()
            try:
                children = sorted(folder.iterdir(), key=lambda p: (not p.is_dir(), p.name.casefold()))
            except OSError:
                return
            for entry in children:
                if entry.name.lower() in SKIP_NAMES or secret_name(entry.name) or entry.is_symlink():
                    continue
                try:
                    resolved = entry.resolve()
                except OSError:
                    continue
                if not resolved.is_relative_to(root):
                    continue
                rel = resolved.relative_to(root).as_posix()
                if entry.is_dir():
                    yield rel, resolved, True, 0
                    yield from _walk(resolved, depth + 1)
                elif entry.is_file():
                    try:
                        size = resolved.stat().st_size
                    except OSError:
                        size = 0
                    yield rel, resolved, False, size
        yield from _walk(base, 0)

    def _execute_server(self, name, args, cancelled=None):
        row = self._server_row()
        if not row or row.get('mode') != 'server':
            raise APIError('연결된 서버 폴더가 없습니다.', 404)
        root = Path(row['root']).resolve()
        if not root.is_dir():
            raise APIError('연결된 서버 폴더를 찾을 수 없습니다.', 404)

        if name == 'linked_folder_list':
            _, base = self._server_resolve(root, args['path'], directory=True)
            if not base.is_dir():
                raise APIError('폴더를 찾을 수 없습니다.', 404)
            try:
                offset = int(args['cursor']) if args.get('cursor') is not None else 0
            except (TypeError, ValueError):
                raise APIError('파일 목록 커서를 확인하세요.') from None
            if not 0 <= offset <= 100000:
                raise APIError('파일 목록 범위를 확인하세요.')
            page_limit = 500
            entries = []
            seen = 0
            truncated = False
            for rel, _, is_dir, size in self._walk_server(root, base, cancelled=cancelled):
                if seen >= offset:
                    if len(entries) >= page_limit:
                        truncated = True
                        break
                    entries.append({'path': rel, 'type': 'directory' if is_dir else 'file', 'size': size})
                seen += 1
            return {
                'folder': row['name'],
                'files': entries,
                'truncated': truncated,
                'next_cursor': str(offset + page_limit) if truncated else None,
            }

        if name == 'linked_folder_glob':
            _, base = self._server_resolve(root, args['path'], directory=True)
            if not base.is_dir():
                raise APIError('폴더를 찾을 수 없습니다.', 404)
            matcher = _glob_to_regex(args.get('glob', '**'))
            limit = int(args.get('limit', 200))
            base_prefix = '' if base == root else base.relative_to(root).as_posix() + '/'
            matches = []
            truncated = False
            for rel, _, is_dir, size in self._walk_server(root, base, cancelled=cancelled):
                if is_dir:
                    continue
                rel_to_base = rel[len(base_prefix):] if base_prefix and rel.startswith(base_prefix) else rel
                if matcher.match(rel_to_base) or matcher.match(rel):
                    if len(matches) >= limit:
                        truncated = True
                        break
                    matches.append({'path': rel, 'size': size})
            return {'folder': row['name'], 'files': matches, 'truncated': truncated}

        if name == 'linked_folder_search':
            _, base = self._server_resolve(root, args['path'], directory=True)
            if not base.is_dir():
                raise APIError('폴더를 찾을 수 없습니다.', 404)
            try:
                regex = re.compile(args['pattern'], re.IGNORECASE)
            except re.error as exc:
                raise APIError('정규식 패턴이 올바르지 않습니다: ' + str(exc)) from None
            matcher = _glob_to_regex(args.get('glob', '**'))
            ctx = int(args.get('context', 0))
            limit = int(args.get('limit', 50))
            base_prefix = '' if base == root else base.relative_to(root).as_posix() + '/'
            matches = []
            truncated = False
            for rel, file_path, is_dir, size in self._walk_server(root, base, cancelled=cancelled):
                if is_dir or size > MAX_SEARCH_FILE_BYTES:
                    continue
                rel_to_base = rel[len(base_prefix):] if base_prefix and rel.startswith(base_prefix) else rel
                if not (matcher.match(rel_to_base) or matcher.match(rel)):
                    continue
                try:
                    data = file_path.read_bytes()
                except OSError:
                    continue
                if b'\0' in data:
                    continue
                try:
                    lines = data.decode('utf-8-sig').replace('\r\n', '\n').splitlines()
                except UnicodeDecodeError:
                    continue
                for idx, line in enumerate(lines):
                    if regex.search(line):
                        if len(matches) >= limit:
                            truncated = True
                            break
                        entry = {'path': rel, 'line': idx + 1, 'text': redact(line[:400])}
                        if ctx > 0:
                            lo = max(0, idx - ctx)
                            hi = min(len(lines), idx + ctx + 1)
                            entry['context'] = [
                                {'line': n + 1, 'text': redact(lines[n][:300])}
                                for n in range(lo, hi)
                            ]
                        matches.append(entry)
                if truncated:
                    break
            return {'folder': row['name'], 'matches': matches, 'truncated': truncated}

        if name == 'linked_folder_read':
            _, target = self._server_resolve(root, args['path'], directory=False)
            if not target.is_file():
                raise APIError('파일을 찾을 수 없습니다.', 404)
            size = target.stat().st_size
            rel = target.relative_to(root).as_posix()
            if size > MAX_FILE:
                raise APIError('텍스트 읽기 한도는 4 MB입니다.', 413)
            data = target.read_bytes()
            if b'\0' in data:
                return {
                    'folder': row['name'],
                    'path': rel,
                    'binary': True,
                    'bytes': size,
                    'note': '바이너리 파일이므로 텍스트로 읽을 수 없습니다.',
                }
            try:
                text = data.decode('utf-8-sig').replace('\r\n', '\n')
            except UnicodeDecodeError:
                return {
                    'folder': row['name'],
                    'path': rel,
                    'binary': True,
                    'bytes': size,
                    'note': 'UTF-8 텍스트 파일이 아닙니다.',
                }
            offset = int(args.get('offset', 1))
            limit = int(args.get('limit', 300))
            lines = text.splitlines(keepends=True)
            chunk = ''.join(lines[offset - 1:offset - 1 + limit])
            truncated = len(chunk) > MAX_READ_CHARS
            visible = chunk[:MAX_READ_CHARS]
            completed = len(visible.splitlines(keepends=True))
            if truncated and visible and not visible.endswith('\n'):
                completed = max(0, completed - 1)
            safe_text = redact(visible)
            return {
                'folder': row['name'],
                'path': rel,
                'content': safe_text,
                'redacted': safe_text != visible,
                'offset': offset,
                'end_line': offset - 1 + completed,
                'total_lines': len(lines),
                'bytes': size,
                'truncated': truncated or (offset - 1 + limit < len(lines)),
            }

        raise APIError('알 수 없는 연결 폴더 도구입니다: ' + name)
