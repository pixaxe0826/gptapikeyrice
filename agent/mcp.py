"""Project-scoped MCP discovery and calls through the official Python SDK."""
from collections import deque
from contextlib import nullcontext
from hashlib import sha256
import json
import logging
import os
from pathlib import Path
import re
import threading
import time
from urllib.parse import urlsplit
from uuid import uuid4

from provider import APIError
from runtime_paths import tls_context
from .evidence import clean
from .files import redact, register_secret
from .store import encode
from .transport import Cancelled

NAME = re.compile(r'[A-Za-z0-9_-]{1,64}\Z')
ENV_NAME = re.compile(r'[A-Za-z_][A-Za-z0-9_]{0,127}\Z')
PERMISSIONS = ('auto', 'ask', 'deny')
MAX_PAYLOAD = 4_000_000


def read_toml(text):
    try:
        import tomllib
    except ImportError:
        import tomli as tomllib
    if not isinstance(text, str) or len(text) > 250000:
        raise APIError('MCP TOML 파일 크기를 확인하세요.')
    try:
        return tomllib.loads(text)
    except ValueError:
        raise APIError('MCP TOML 파일을 읽지 못했습니다.') from None


def function_name(server, tool):
    source = 'mcp__' + server + '__' + tool
    safe = re.sub(r'[^A-Za-z0-9_-]', '_', source)
    if source == safe and len(safe) <= 64 and '__' not in server:
        return safe
    return safe[:51] + '_' + sha256(source.encode()).hexdigest()[:12]


def checked_config(raw):
    if not isinstance(raw, dict):
        raise APIError('MCP 서버 설정을 확인하세요.')
    command, url = raw.get('command'), raw.get('url')
    if bool(command) == bool(url):
        raise APIError('MCP command 또는 url 하나를 입력하세요.')
    if command and not isinstance(command, str):
        raise APIError('MCP command 형식을 확인하세요.')
    if url:
        try:
            parsed = urlsplit(url)
            valid = (parsed.scheme == 'https' or
                     parsed.scheme == 'http' and parsed.hostname in ('127.0.0.1', 'localhost', '::1'))
            if not valid or not parsed.hostname or parsed.username or parsed.password or parsed.query or parsed.fragment:
                raise ValueError()
        except (ValueError, TypeError, AttributeError):
            raise APIError('MCP URL에는 인증 정보를 제외하고 HTTPS 또는 로컬 HTTP 주소를 입력하세요.') from None
    config = {key: raw[key] for key in ('command', 'cwd', 'url', 'bearer_token_env_var') if raw.get(key)}
    if raw.get('bearer_token_env_var') and (not isinstance(raw['bearer_token_env_var'], str)
                                           or not ENV_NAME.fullmatch(raw['bearer_token_env_var'])):
        raise APIError('MCP 환경 변수 이름을 확인하세요.')
    for key in ('args', 'enabled_tools', 'disabled_tools'):
        value = raw.get(key, [])
        if not isinstance(value, list) or len(value) > 200 or any(not isinstance(s, str) for s in value):
            raise APIError('MCP 목록 설정을 확인하세요.')
        config[key] = value
    config['enabled'] = raw.get('enabled', True)
    if type(config['enabled']) is not bool:
        raise APIError('MCP enabled 값을 확인하세요.')
    config['trusted'] = raw.get('trusted', False)
    if type(config['trusted']) is not bool:
        raise APIError('MCP 서버 신뢰 설정을 확인하세요.')
    config['permission'] = raw.get('permission', 'ask')
    config['tool_permissions'] = raw.get('tool_permissions', {})
    if (config['permission'] not in PERMISSIONS or not isinstance(config['tool_permissions'], dict)
            or len(config['tool_permissions']) > 200
            or any(value not in PERMISSIONS for value in config['tool_permissions'].values())):
        raise APIError('MCP 권한은 auto, ask, deny 중 하나입니다.')
    for key, default in (('startup_timeout_sec', 10), ('tool_timeout_sec', 60)):
        value = raw.get(key, default)
        if type(value) not in (int, float) or not .1 <= value <= 300:
            raise APIError('MCP 시간 제한은 0.1~300초입니다.')
        config[key] = value
    serialized = encode(config)
    if len(serialized) > 50000 or redact(serialized) != serialized or '\\u0000' in serialized:
        raise APIError('MCP 명령과 인자에서 비밀값을 제거하고 환경 변수에 입력하세요.')
    if 'cwd' in config and not isinstance(config['cwd'], str):
        raise APIError('MCP cwd 형식을 확인하세요.')
    return config


def included(config, name):
    return (not config['enabled_tools'] or name in config['enabled_tools']) and name not in config['disabled_tools']


class SecretLog:
    """Drain child stderr continuously and retain only a redacted tail in memory."""
    def __init__(self):
        reader, writer = os.pipe()
        self.writer = os.fdopen(writer, 'w', encoding='utf-8')
        self.lines = deque(maxlen=40)
        threading.Thread(target=self.drain, args=(reader,), daemon=True).start()

    def drain(self, reader):
        with os.fdopen(reader, 'rb') as stream:
            while chunk := stream.readline(65536):
                if chunk.endswith(b'\n') or len(chunk) < 65536:
                    self.lines.append(redact(chunk.decode('utf-8', errors='replace'))[:1000])
                else:
                    while chunk and not chunk.endswith(b'\n'):
                        chunk = stream.readline(65536)

    def close(self):
        self.writer.close()


class Connection:
    def __init__(self, config, secrets, cwd):
        self.lock = threading.RLock()
        self.config, self.secrets, self.cwd = config, secrets, cwd
        self.worker = self.context = self.client = self.stderr = None
        self.tools = []
        self.failure = ''
        self.retry_after = 0

    def connect(self):
        from anyio.from_thread import start_blocking_portal
        from mcp import Client, StdioServerParameters
        from mcp.client.stdio import stdio_client
        from mcp.client.streamable_http import streamable_http_client
        from contextlib import asynccontextmanager
        import httpx2

        config = self.config
        logger = logging.getLogger('mcp')
        logger.propagate = False
        if not logger.handlers:
            logger.addHandler(logging.NullHandler())
        timeout = config['startup_timeout_sec']
        env = self.secrets.get('env', {})
        for value in env.values():
            if len(value) >= 8:
                register_secret(value)
        if 'command' in config:
            self.stderr = SecretLog()
            target = stdio_client(StdioServerParameters(command=config['command'], args=config['args'],
                                                        cwd=self.cwd, env=env), errlog=self.stderr.writer)
        else:
            token = self.secrets.get('bearer_token') or os.environ.get(config.get('bearer_token_env_var', ''))
            if token:
                register_secret(token)
            if token and urlsplit(config['url']).scheme != 'https' and urlsplit(config['url']).hostname not in (
                    'localhost', '127.0.0.1', '::1'):
                raise APIError('MCP 토큰은 HTTPS로만 전송할 수 있습니다.')
            if config.get('bearer_token_env_var') and not token:
                raise APIError('MCP bearer 토큰 환경 변수가 설정되지 않았습니다.')
            headers = {'Authorization': 'Bearer ' + token} if token else {}
            http = httpx2.AsyncClient(headers=headers, trust_env=False, follow_redirects=False,
                                      timeout=config['tool_timeout_sec'], verify=tls_context())
            target = streamable_http_client(config['url'], http_client=http)

        @asynccontextmanager
        async def managed():
            async with http if 'url' in config else nullcontext():
                async with Client(target, read_timeout_seconds=timeout) as client:
                    yield client

        self.worker = start_blocking_portal()
        self.portal = self.worker.__enter__()
        self.context = self.portal.wrap_async_context_manager(managed())
        self.client = self.context.__enter__()
        self.failure = ''

    def discover(self, refresh=False, start=True):
        with self.lock:
            if not self.client and not start:
                return []
            if self.client and not refresh:
                return self.tools
            if time.monotonic() < self.retry_after and not refresh:
                return []
            try:
                if not self.client:
                    self.connect()
                tools, cursor = [], None
                for _ in range(10):
                    from functools import partial
                    page = self.portal.call(partial(self.client.list_tools, cursor=cursor, cache_mode='refresh'))
                    tools.extend(page.tools)
                    cursor = page.next_cursor
                    if not cursor or len(tools) >= 200:
                        break
                self.tools = [tool for tool in tools[:200] if included(self.config, tool.name)]
            except Exception as exc:
                self.fail(exc)
            return self.tools

    def invoke(self, tool, args, cancelled):
        from concurrent.futures import TimeoutError as FutureTimeout
        with self.lock:
            if cancelled():
                raise Cancelled()
            if not self.client:
                raise APIError('MCP 서버 연결을 다시 확인하세요.', 503)
            future = self.portal.start_task_soon(self.client.call_tool, tool, args, self.config['tool_timeout_sec'])
            try:
                deadline = time.monotonic() + self.config['tool_timeout_sec']
                while not cancelled() and time.monotonic() < deadline:
                    try:
                        return future.result(timeout=.15).model_dump(mode='json', by_alias=True, exclude_none=True)
                    except FutureTimeout:
                        if future.done():
                            raise
                future.cancel()
                if cancelled():
                    raise Cancelled()
                raise TimeoutError()
            except Cancelled:
                raise
            except Exception as exc:
                self.fail(exc)
                raise APIError('MCP 도구 호출이 실패했습니다. 서버 상태를 확인하세요.', 502) from None

    def fail(self, exc):
        self.failure = 'MCP 연결 오류 (' + type(exc).__name__ + ')'
        self.retry_after = time.monotonic() + 2
        self.close()

    def close(self):
        with self.lock:
            if self.context and self.client:
                try:
                    self.context.__exit__(None, None, None)
                except Exception:
                    pass
            if self.worker:
                self.worker.__exit__(None, None, None)
            if self.stderr:
                self.stderr.close()
            self.worker = self.context = self.client = None
            self.tools = []

    def status(self):
        return {'status': 'ready' if self.client else 'error' if self.failure else 'idle',
                'note': self.failure, 'protocol': self.client.protocol_version if self.client else None,
                'logs': ''.join(self.stderr.lines.copy()) if self.stderr else '',
                'tools': [{'name': t.name, 'description': redact(t.description or '')[:500]} for t in self.tools]}


class MCP:
    def __init__(self, router):
        self.router = router
        self.store = router.store
        self.lock = threading.RLock()
        self.connections = {}
        with self.store.connect() as db:
            db.execute('''CREATE TABLE IF NOT EXISTS mcp_servers(
                scope TEXT, name TEXT, config TEXT, credentials TEXT, PRIMARY KEY(scope,name))''')

    def scope(self, project):
        return self.router.projects.get(project)['id'] if project else ''

    def configuration(self, scope):
        with self.store.connect() as db:
            return {row['name']: ({'trusted': False, **json.loads(row['config'])}, row['credentials']) for row in
                    db.execute('SELECT * FROM mcp_servers WHERE scope=?', (scope,))}

    def effective(self, project):
        parent=self.router.projects.get(project)['config'].get('parent_project_id')
        inherited=self.configuration(parent) if parent else {}
        return self.router.plugins.mcp_servers(project) | self.configuration('') | inherited | self.configuration(project)

    def credentials(self, ref):
        return self.router.manager.server.secret_backend(ref)

    def put(self, scope, name, raw, *, allow_trust=True):
        if not isinstance(name, str) or not NAME.fullmatch(name):
            raise APIError('MCP 서버 이름을 확인하세요.')
        config = checked_config(raw)
        if not allow_trust:
            config['trusted'] = False
        with self.lock:
            previous, old = self.configuration(scope).get(name, ({}, None))
            ref = old
            if 'env' in raw or 'bearer_token' in raw:
                secret = json.loads(self.credentials(old).load()) if old else {}
                if 'env' in raw:
                    env = raw['env']
                    if (not isinstance(env, dict) or len(env) > 100 or any(
                            not isinstance(key,str) or not ENV_NAME.fullmatch(key) or not isinstance(value, str) or '\0' in value
                            or len(value) > 8192 for key, value in env.items())):
                        raise APIError('MCP 환경 변수 설정을 확인하세요.')
                    secret['env'] = env
                    config['env_names'] = sorted(env)
                else:
                    config['env_names'] = previous.get('env_names', [])
                if 'bearer_token' in raw:
                    token = raw['bearer_token']
                    if not isinstance(token, str) or token and not re.fullmatch(r'[\x21-\x7e]{8,8192}', token):
                        raise APIError('MCP bearer 토큰 형식을 확인하세요.')
                    secret['bearer_token'] = token
                ref = 'mcp-' + uuid4().hex + '.dpapi'
                self.credentials(ref).save(encode(secret))
            else:
                config['env_names'] = previous.get('env_names', [])
            try:
                with self.store.connect() as db:
                    db.execute('INSERT OR REPLACE INTO mcp_servers VALUES(?,?,?,?)', (scope, name, encode(config), ref))
            except Exception:
                if ref and ref != old:
                    self.credentials(ref).delete()
                raise
            if old and ref != old:
                self.remove_credentials_if_unused(old)
            self.invalidate(scope, name)
        return config

    def invalidate(self, scope, name):
        for key in tuple(self.connections):
            if key[1] == name and (not scope or key[0] == scope):
                self.connections.pop(key).close()

    def close_plugins(self, name, scope):
        prefix='plugin-'+name+'__'
        with self.lock:
            for key in tuple(self.connections):
                if key[1].startswith(prefix) and (not scope or key[0]==scope):
                    self.connections.pop(key).close()

    def set_enabled(self, scope, name, enabled):
        with self.lock:
            row = self.configuration(scope).get(name)
            inherited = row is None
            if row is None and scope:
                row = self.effective(scope).get(name)
            if row is None or type(enabled) is not bool:
                raise APIError('MCP 서버와 상태를 확인하세요.')
            config, ref = row
            if inherited:
                config['trusted'] = False
            config['enabled'] = enabled
            with self.store.connect() as db:
                db.execute('INSERT OR REPLACE INTO mcp_servers VALUES(?,?,?,?)', (scope, name, encode(config), ref))
            self.invalidate(scope, name)

    def remove_credentials_if_unused(self, ref):
        with self.store.connect() as db:
            used = db.execute('SELECT 1 FROM mcp_servers WHERE credentials=? LIMIT 1',(ref,)).fetchone()
        if not used:
            self.credentials(ref).delete()

    def remove(self, scope, name):
        with self.lock:
            row = self.configuration(scope).get(name)
            with self.store.connect() as db:
                db.execute('DELETE FROM mcp_servers WHERE scope=? AND name=?', (scope, name))
            if row and row[1]:
                self.remove_credentials_if_unused(row[1])
            self.invalidate(scope, name)

    def import_config(self, scope, text):
        servers = read_toml(text).get('mcp_servers', {})
        if not isinstance(servers, dict) or not servers or len(servers) > 40:
            raise APIError('mcp_servers 설정을 확인하세요.')
        for name, config in servers.items():
            self.put(scope, name, config, allow_trust=False)

    @staticmethod
    def allowed(config, flags):
        return (config['enabled'] and ('url' not in config or flags['internet'])
                and ('command' not in config or flags['commands'] and flags['backend'] != 'container'))

    @staticmethod
    def trusted_for_plan(config):
        return config.get('trusted') is True

    def connection(self, project, name, row):
        config, ref = row
        flags = self.router.projects.get(project)['config'] if project else {
            'internet': True, 'commands': True, 'backend': 'local',
        }
        if not self.allowed(config, flags):
            return None
        with self.lock:
            key = (project, name)
            existing = self.connections.get(key)
            if existing and (existing.config != config or existing.ref != ref):
                self.connections.pop(key).close()
            if key not in self.connections:
                if project:
                    cwd = self.router.files.path(project, config.get('cwd', '.'), directory=True)
                else:
                    root = (self.store.directory / 'mcp-global').resolve()
                    root.mkdir(mode=0o700, exist_ok=True)
                    cwd = (root / config.get('cwd', '.')).resolve()
                    if not cwd.is_relative_to(root) or not cwd.is_dir():
                        raise APIError('전역 연결 시험의 작업 폴더는 MCP 시험 폴더 내부여야 합니다.')
                secrets = json.loads(self.credentials(ref).load()) if ref else {}
                self.connections[key] = Connection(config, secrets, cwd)
                self.connections[key].ref = ref
            return self.connections[key]

    def schemas(self, run, limit=96):
        available = {}
        project = run['project_id']
        for name, row in sorted(self.effective(project).items()):
            if len(available)>=limit:break
            try:
                connection = self.run_connection(run, name, row)
                if not connection:
                    continue
                start = run['config'].get('mode') != 'plan' or 'command' not in row[0]
                for tool in sorted(connection.discover(start=start), key=lambda tool: tool.name):
                    if run['config'].get('mode') == 'plan' and not self.read_only(tool):
                        continue
                    permission = row[0]['tool_permissions'].get(tool.name, row[0]['permission'])
                    if permission == 'deny':
                        continue
                    alias = function_name(name, tool.name)
                    schema = clean(tool.input_schema)
                    if alias in available or len(encode(schema)) > 26000 or len(available) >= limit:
                        continue
                    definition = {'type': 'function', 'name': alias, 'strict': False,
                                  'description': redact(tool.description or '')[:2000], 'parameters': schema}
                    available[alias] = (name, tool.name, definition)
            except APIError:
                continue
        run['mcp_tools'] = available
        return [item[2] for item in available.values()]

    @staticmethod
    def read_only(tool):
        return getattr(getattr(tool, 'annotations', None), 'read_only_hint', None) is True

    def run_connection(self, run, name, row):
        project = run['project_id']
        if run['config'].get('mode') != 'plan':
            return self.connection(project, name, row)
        if not self.trusted_for_plan(row[0]):
            return None
        if 'command' in row[0]:
            # A new stdio connection would launch a command during a read-only run.
            with self.lock:
                existing = self.connections.get((project, name))
                if (self.allowed(row[0], self.router.projects.get(project)['config'])
                        and existing and existing.client and existing.config == row[0] and existing.ref == row[1]):
                    return existing
            return None
        return self.connection(project, name, row)

    def call(self, name, args, run, cancelled):
        server, tool, _ = run.get('mcp_tools', {}).get(name, (None, None, None))
        row = self.effective(run['project_id']).get(server)
        if row is None or not included(row[0], tool):
            raise APIError('MCP 도구가 이 실행에 등록되지 않았습니다.')
        plan = run['config'].get('mode') == 'plan'
        if plan and not self.trusted_for_plan(row[0]):
            raise APIError('계획 모드에서는 신뢰한 MCP 서버만 사용할 수 있습니다.', 403)
        connection = self.run_connection(run, server, row)
        if not connection:
            raise APIError('MCP 서버가 이 프로젝트에서 비활성화되어 있습니다.', 403)
        permission = row[0]['tool_permissions'].get(tool, row[0]['permission'])
        if permission == 'deny':
            raise APIError('MCP 도구 실행이 거절되었습니다.', 403)
        if plan and not any(
                item.name == tool and self.read_only(item) for item in connection.discover(start='command' not in row[0])):
            raise APIError('계획 모드에서는 읽기 전용으로 표시된 MCP 도구만 사용할 수 있습니다.', 403)
        self.router.authorize(name, args, run, cancelled, 'ask' if permission == 'ask' else 'allow')
        if plan and self.effective(run['project_id']).get(server) != row:
            raise APIError('MCP 서버 설정이 변경됐습니다. 다시 선택하세요.', 409)
        return self.router.with_hooks(name,args,run,cancelled,lambda:self.invoke(connection,server,tool,args,cancelled))

    def invoke(self,connection,server,tool,args,cancelled):
        result = clean(connection.invoke(tool, args, cancelled))
        if len(encode(result).encode()) > MAX_PAYLOAD:
            raise APIError('MCP 결과가 저장 한도인 4MB를 넘었습니다.', 413)
        return {'server': server, 'tool': tool, 'status': 'failed' if result.get('isError') else 'completed',
                'mcp_result': result}

    def listing(self, project, scope):
        rows = self.configuration(scope) if scope else self.configuration('')
        if project and scope:
            rows = self.effective(project)
        scoped = self.configuration(scope)
        values = []
        for name, (config, credentials) in rows.items():
            with self.lock:
                connection = self.connections.get((project if scope else None, name))
            status = connection.status() if connection else {'status': 'idle' if config['enabled'] else 'disabled', 'tools': [], 'logs': ''}
            values.append({'name': name, 'config': config, 'inherits': name not in scoped,
                           'credentials_stored': bool(credentials), **status})
        return values

    def refresh(self, project, name):
        rows = self.effective(project) if project else self.configuration('')
        row = rows.get(name)
        if row:
            connection = self.connection(project, name, row)
            if connection:
                connection.discover(refresh=True)

    def close(self):
        with self.lock:
            for connection in self.connections.values():
                connection.close()
            self.connections.clear()
