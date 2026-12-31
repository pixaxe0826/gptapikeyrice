"""OpenAI-compatible Local AI Server provider (V100 / VoltaXceed / vLLM / llama.cpp / Ollama).

Bridges gptapikeyrice's durable Responses-shaped run history to standard
/v1/chat/completions (and optional /v1/responses) endpoints over SSH tunnel
(http://127.0.0.1:<port>/v1) or private LAN (http://192.168.x.y:<port>/v1).
"""
from copy import deepcopy
import json
from pathlib import Path
import re
import shlex
import subprocess
import threading
import time
from urllib import error, request
from urllib.parse import urlsplit
from uuid import uuid4

from config import validate_model
from provider import APIError, read_events, token_usage
from runtime_paths import tls_context
from secure_backends import private_write
from .files import register_secret
from .transport import (
    Cancelled, RETRYABLE_STATUSES, RETRY_BACKOFFS,
    collect_response, parse_retry_after, retry_delay, sleep_cancellable,
)

LOCAL_PREFIX = 'local/'
DEFAULT_CONFIG = {
    'enabled': False,
    'name': '로컬 V100 서버',
    'base_url': 'http://127.0.0.1:8000/v1',
    'api_mode': 'chat_completions',
    'context_window': 32768,
    'timeout_seconds': 300,
    'enable_tools': True,
    'lightweight_tools': True,
    'send_reasoning_effort': False,
    'default_model': '',
    # On-demand V100 model loading (odyssey -> V100 signal)
    'on_demand_load': False,
    'auto_load_on_select': True,
    'loader_mode': 'ssh',  # 'ssh' | 'http' | 'poll_only'
    'ssh_target': '',
    'ssh_port': 22,
    'ssh_identity_file': '',
    'ssh_load_command': '',
    'ssh_unload_command': '',
    'control_url': '',
    'control_unload_url': '',
    'load_timeout_seconds': 300,
    'catalog_models': [],
}
SSH_TARGET_RE = re.compile(r'^[A-Za-z0-9][A-Za-z0-9._@:\[\]-]{0,159}$')

# Compact core tool subset for local models so schema size stays small and tool-call accuracy stays high.
LOCAL_LIGHTWEIGHT_TOOLS = frozenset({
    'list_files', 'read_file', 'write_file', 'apply_patch',
    'search_files', 'glob_files', 'run_command', 'poll_command', 'stop_command',
    'run_project_check', 'update_plan', 'ask_user_question',
    'create_artifact', 'update_artifact', 'lsp_diagnostics',
    'linked_folder_list', 'linked_folder_glob', 'linked_folder_search', 'linked_folder_read',
})


def strip_local_prefix(model: str) -> str:
    if isinstance(model, str) and model.lower().startswith(LOCAL_PREFIX):
        return model[len(LOCAL_PREFIX):]
    return str(model or '')


def normalize_base_url(value: str) -> str:
    if not isinstance(value, str):
        raise APIError('로컬 AI 서버 주소(Base URL)를 입력하세요.')
    url = value.strip().rstrip('/')
    if not url or len(url) > 1024 or any(ord(ch) <= 32 for ch in url):
        raise APIError('로컬 AI 서버 주소 형식을 확인하세요. 예: http://127.0.0.1:8000/v1')
    parsed = urlsplit(url)
    if parsed.scheme not in ('http', 'https') or not parsed.hostname:
        raise APIError('http:// 또는 https:// 로 시작하는 서버 주소를 입력하세요.')
    if parsed.username or parsed.password or parsed.query or parsed.fragment:
        raise APIError('서버 주소에는 인증 정보, 쿼리 또는 프래그먼트를 포함하지 마세요.')
    return url


def _endpoint_url(base_url: str, suffix: str) -> str:
    base = base_url.rstrip('/')
    if suffix.startswith('/v1/') and base.endswith('/v1'):
        return base + suffix[3:]
    if not base.endswith('/v1') and suffix.startswith('/'):
        return base + suffix
    return base + suffix


def _build_opener():
    class NoRedirect(request.HTTPRedirectHandler):
        def redirect_request(self, *args, **kwargs):
            return None

    return request.build_opener(
        request.ProxyHandler({}),
        NoRedirect(),
        request.HTTPSHandler(context=tls_context()),
    )


def validate_local_config(body, *, base=None):
    if not isinstance(body, dict):
        raise APIError('로컬 AI 서버 설정 형식을 확인하세요.')
    cfg = dict(DEFAULT_CONFIG if base is None else base)

    if 'enabled' in body:
        if type(body['enabled']) is not bool:
            raise APIError('활성화 여부는 true/false여야 합니다.')
        cfg['enabled'] = body['enabled']
    if 'name' in body:
        name = str(body['name'] or '').strip()
        if not 1 <= len(name) <= 80:
            raise APIError('서버 이름은 1~80자로 입력하세요.')
        cfg['name'] = name
    if 'base_url' in body:
        cfg['base_url'] = normalize_base_url(body['base_url'])
    if 'api_mode' in body:
        mode = body['api_mode']
        if mode not in ('chat_completions', 'responses'):
            raise APIError('API 형식은 chat_completions 또는 responses여야 합니다.')
        cfg['api_mode'] = mode
    if 'context_window' in body:
        try:
            ctx = int(body['context_window'])
        except (TypeError, ValueError):
            raise APIError('컨텍스트 크기를 정수로 입력하세요.') from None
        if not 2048 <= ctx <= 1_048_576:
            raise APIError('컨텍스트 크기는 2,048~1,048,576 토큰 사이로 입력하세요.')
        cfg['context_window'] = ctx
    if 'timeout_seconds' in body:
        try:
            sec = int(body['timeout_seconds'])
        except (TypeError, ValueError):
            raise APIError('요청 타임아웃을 초 단위 정수로 입력하세요.') from None
        if not 15 <= sec <= 1800:
            raise APIError('요청 타임아웃은 15~1800초 사이로 입력하세요.')
        cfg['timeout_seconds'] = sec
    for flag in ('enable_tools', 'lightweight_tools', 'send_reasoning_effort', 'on_demand_load', 'auto_load_on_select'):
        if flag in body:
            if type(body[flag]) is not bool:
                raise APIError(f'{flag} 설정을 확인하세요.')
            cfg[flag] = body[flag]
    if 'default_model' in body:
        dm = str(body['default_model'] or '').strip()
        if dm:
            dm = strip_local_prefix(dm)
            try:
                validate_model(LOCAL_PREFIX + dm)
            except ValueError as exc:
                raise APIError(str(exc)) from None
        cfg['default_model'] = dm
    if 'loader_mode' in body:
        lmode = body['loader_mode']
        if lmode not in ('ssh', 'http', 'poll_only'):
            raise APIError('신호 전송 방식은 ssh, http, poll_only 중 하나여야 합니다.')
        cfg['loader_mode'] = lmode
    if 'ssh_target' in body:
        target = str(body['ssh_target'] or '').strip()
        if target and not SSH_TARGET_RE.fullmatch(target):
            raise APIError('SSH 대상 형식을 확인하세요. 예: v100 또는 user@192.168.0.50')
        cfg['ssh_target'] = target
    if 'ssh_port' in body:
        try:
            port = int(body['ssh_port'])
        except (TypeError, ValueError):
            raise APIError('SSH 포트를 정수로 입력하세요.') from None
        if not 1 <= port <= 65535:
            raise APIError('SSH 포트는 1~65535 사이로 입력하세요.')
        cfg['ssh_port'] = port
    if 'ssh_identity_file' in body:
        ident = str(body['ssh_identity_file'] or '').strip()
        if ident and (len(ident) > 512 or ident.startswith('-') or any(ord(ch) < 32 for ch in ident)):
            raise APIError('SSH 키 파일 경로 형식을 확인하세요.')
        cfg['ssh_identity_file'] = ident
    for cmd_key in ('ssh_load_command', 'ssh_unload_command'):
        if cmd_key in body:
            cmd = str(body[cmd_key] or '').strip()
            if cmd and (len(cmd) > 1024 or any(ch in cmd for ch in ('\x00', '\r', '\n'))):
                raise APIError('SSH 명령은 1024자 이하의 한 줄 명령으로 입력하세요.')
            cfg[cmd_key] = cmd
    for url_key in ('control_url', 'control_unload_url'):
        if url_key in body:
            raw_u = str(body[url_key] or '').strip()
            cfg[url_key] = normalize_base_url(raw_u) if raw_u else ''
    if 'load_timeout_seconds' in body:
        try:
            lt = int(body['load_timeout_seconds'])
        except (TypeError, ValueError):
            raise APIError('로딩 대기 시간을 초 단위 정수로 입력하세요.') from None
        if not 15 <= lt <= 1800:
            raise APIError('로딩 대기 시간은 15~1800초 사이로 입력하세요.')
        cfg['load_timeout_seconds'] = lt
    if 'catalog_models' in body:
        cfg['catalog_models'] = normalize_catalog_models(body['catalog_models'])
    return cfg


def normalize_catalog_models(value) -> list[dict]:
    """Parse catalog models from list[dict|str] or newline-delimited 'model_id|context_window' text."""
    if value is None or value == '':
        return []
    raw_items = value.splitlines() if isinstance(value, str) else value
    if not isinstance(raw_items, list):
        raise APIError('모델 카탈로그 형식을 확인하세요.')
    out = []
    seen = set()
    for item in raw_items:
        raw_id = ''
        ctx = None
        if isinstance(item, str):
            line = item.split('#', 1)[0].strip()
            if not line:
                continue
            if '|' in line:
                raw_id, ctx_part = [p.strip() for p in line.split('|', 1)]
                if ctx_part:
                    try:
                        ctx = int(ctx_part)
                    except ValueError:
                        raise APIError(f'모델 카탈로그 컨텍스트 숫자 오류: {line}') from None
            else:
                raw_id = line
        elif isinstance(item, dict):
            raw_id = str(item.get('id') or item.get('raw_id') or '').strip()
            if item.get('context_window') is not None and item.get('context_window') != '':
                try:
                    ctx = int(item['context_window'])
                except (TypeError, ValueError):
                    raise APIError('모델 카탈로그 컨텍스트 크기는 정수여야 합니다.') from None
        else:
            continue
        if not raw_id:
            continue
        clean_id = strip_local_prefix(raw_id)
        try:
            validate_model(LOCAL_PREFIX + clean_id)
        except ValueError as exc:
            raise APIError(f'잘못된 로컬 모델 이름({raw_id}): {exc}') from None
        if ctx is not None and not 2048 <= ctx <= 1_048_576:
            raise APIError(f'모델({clean_id}) 컨텍스트 크기는 2,048~1,048,576 사이여야 합니다.')
        key = clean_id.lower()
        if key in seen:
            continue
        seen.add(key)
        entry = {'id': clean_id}
        if ctx is not None:
            entry['context_window'] = ctx
        out.append(entry)
        if len(out) >= 50:
            break
    return out


def _model_matches(target_raw: str, live_raw_ids: list[str]) -> bool:
    want = strip_local_prefix(target_raw).strip().lower()
    if not want:
        return bool(live_raw_ids)
    for item in live_raw_ids:
        live = strip_local_prefix(item).strip().lower()
        if not live:
            continue
        if live == want or live.endswith('/' + want) or want.endswith('/' + live):
            return True
    return False


class LocalModelLoader:
    """On-demand V100 model loader: signals V100 over SSH or HTTP and polls until ready."""

    def __init__(self, owner: 'LocalAIModels'):
        self.owner = owner
        self.lock = threading.RLock()
        self.generation = 0
        self.state = 'idle'  # idle | unloaded | loading | ready | unloading | error
        self.target_model = ''
        self.loaded_models: list[str] = []
        self.started_at = 0.0
        self.finished_at = 0.0
        self.last_probe_at = 0.0
        self.message = ''
        self.error = ''
        self.log_lines: list[str] = []
        self._cancel_event: threading.Event | None = None
        self._proc: subprocess.Popen | None = None
        self._thread: threading.Thread | None = None
        self.poll_interval = 1.0  # seconds; overridable in tests

    def is_loading_or_unloading(self) -> bool:
        with self.lock:
            return self.state in ('loading', 'unloading')

    def _can_load(self, cfg: dict) -> bool:
        mode = cfg.get('loader_mode', 'ssh')
        if mode == 'ssh':
            return bool(cfg.get('ssh_target') and cfg.get('ssh_load_command'))
        if mode == 'http':
            return bool(cfg.get('control_url'))
        return mode == 'poll_only'

    def _can_unload(self, cfg: dict) -> bool:
        mode = cfg.get('loader_mode', 'ssh')
        if mode == 'ssh':
            return bool(cfg.get('ssh_target') and cfg.get('ssh_unload_command'))
        if mode == 'http':
            return bool(cfg.get('control_unload_url') or cfg.get('control_url'))
        return False

    def _normalize_target(self, model: str | None, cfg: dict) -> tuple[str, str]:
        raw = strip_local_prefix(model or '').strip()
        if not raw:
            if cfg.get('default_model'):
                raw = cfg['default_model']
            elif cfg.get('catalog_models'):
                raw = cfg['catalog_models'][0]['id']
            elif self.target_model:
                raw = strip_local_prefix(self.target_model)
        if not raw:
            return '', ''
        full = LOCAL_PREFIX + raw
        validate_model(full)
        return full, raw

    def _snapshot_locked(self, cfg: dict, requested_model: str = '') -> dict:
        target = requested_model or self.target_model
        raw_target = strip_local_prefix(target) if target else ''
        live_raw = [strip_local_prefix(m) for m in self.loaded_models]
        matched = bool(raw_target and _model_matches(raw_target, live_raw)) if raw_target else bool(live_raw)
        elapsed = 0.0
        if self.state in ('loading', 'unloading') and self.started_at > 0:
            elapsed = round(max(0.0, time.monotonic() - self.started_at), 1)
        elif self.finished_at > self.started_at > 0:
            elapsed = round(self.finished_at - self.started_at, 1)

        if not cfg.get('enabled'):
            effective_state = 'disabled'
            ready = False
        elif not cfg.get('on_demand_load') and self.state not in ('loading', 'unloading'):
            effective_state = 'ready' if matched else 'idle'
            ready = True
        elif self.state in ('loading', 'unloading'):
            if self.state == 'loading' and target and self.target_model and target.lower() != self.target_model.lower():
                effective_state = 'loading'
                ready = False
            else:
                effective_state = self.state
                ready = False
        elif matched:
            effective_state = 'ready'
            ready = True
        elif self.state == 'error' and (not target or target.lower() == self.target_model.lower()):
            effective_state = 'error'
            ready = False
        else:
            effective_state = 'unloaded'
            ready = False

        return {
            'enabled': bool(cfg.get('enabled')),
            'on_demand_load': bool(cfg.get('on_demand_load')),
            'auto_load_on_select': bool(cfg.get('auto_load_on_select', True)),
            'loader_mode': cfg.get('loader_mode', 'ssh'),
            'can_load': self._can_load(cfg),
            'can_unload': self._can_unload(cfg),
            'model': target,
            'target_model': self.target_model,
            'state': effective_state,
            'ready': ready,
            'loaded_models': list(self.loaded_models),
            'message': self.message,
            'error': self.error if effective_state == 'error' else '',
            'log_tail': '\n'.join(self.log_lines[-6:]),
            'elapsed_seconds': elapsed,
        }

    def _probe_live(self, cfg: dict, timeout: float = 2.5) -> tuple[bool, list[dict]]:
        try:
            items, _ = self.owner._fetch_models_from(cfg['base_url'], self.owner.api_key(), timeout=timeout)
            return True, items
        except APIError:
            return False, []

    def _update_loaded_from_items(self, items: list[dict]):
        ids = [m['id'] for m in items]
        with self.lock:
            self.loaded_models = ids
            self.last_probe_at = time.monotonic()
        # Keep owner cache fresh with merged catalog entries
        self.owner._store_live_cache(items)

    def status(self, model: str | None = None, *, probe: bool = True, force_probe: bool = False) -> dict:
        cfg = self.owner.load()
        try:
            full_model, raw_model = self._normalize_target(model, cfg)
        except ValueError as exc:
            raise APIError(str(exc)) from None

        with self.lock:
            if not cfg.get('enabled'):
                return self._snapshot_locked(cfg, full_model)
            if self.state in ('loading', 'unloading'):
                return self._snapshot_locked(cfg, full_model)
            should_probe = probe and (force_probe or (time.monotonic() - self.last_probe_at >= 1.5))

        if should_probe:
            ok, items = self._probe_live(cfg, timeout=2.5)
            with self.lock:
                self.last_probe_at = time.monotonic()
                if ok:
                    self.loaded_models = [m['id'] for m in items]
                    self.owner._store_live_cache(items)
                    if full_model and _model_matches(raw_model, [m['raw_id'] for m in items]):
                        if self.state == 'error' and self.target_model.lower() == full_model.lower():
                            self.error = ''
                        self.state = 'ready'
                        self.target_model = full_model
                        if not self.message or '로딩' in self.message or '언로드' in self.message:
                            self.message = f'{raw_model} 준비 완료'
                    elif self.state == 'ready':
                        self.state = 'unloaded'
                        self.message = ''
                else:
                    self.loaded_models = []
                    if self.state == 'ready':
                        self.state = 'unloaded'
                        self.message = ''

        with self.lock:
            return self._snapshot_locked(cfg, full_model)

    def _build_ssh_argv(self, cfg: dict, remote_cmd: str) -> list[str]:
        argv = [
            'ssh',
            '-o', 'BatchMode=yes',
            '-o', 'ConnectTimeout=10',
            '-o', 'StrictHostKeyChecking=accept-new',
        ]
        port = int(cfg.get('ssh_port') or 22)
        if port != 22:
            argv += ['-p', str(port)]
        ident = (cfg.get('ssh_identity_file') or '').strip()
        if ident:
            argv += ['-i', str(Path(ident).expanduser())]
        argv += ['--', cfg['ssh_target'], remote_cmd]
        return argv

    def _render_command(self, template: str, raw_model: str) -> str:
        if '{model}' in template:
            return template.replace('{model}', shlex.quote(raw_model))
        return template

    def _append_log(self, gen: int, line: str):
        text = line.strip()
        if not text:
            return
        with self.lock:
            if gen != self.generation:
                return
            self.log_lines.append(text[:300])
            if len(self.log_lines) > 20:
                self.log_lines = self.log_lines[-20:]

    def _cancel_locked(self, next_state: str = 'unloaded', next_message: str = ''):
        self.generation += 1
        if self._cancel_event:
            self._cancel_event.set()
            self._cancel_event = None
        proc = self._proc
        self._proc = None
        if proc is not None and proc.poll() is None:
            try:
                proc.terminate()
            except OSError:
                pass
        self.state = next_state
        if next_message:
            self.message = next_message

    def cancel(self) -> dict:
        cfg = self.owner.load()
        with self.lock:
            self._cancel_locked(next_state='unloaded', next_message='로컬 모델 로딩을 취소했습니다.')
            self.error = ''
            return self._snapshot_locked(cfg, self.target_model)

    def close(self):
        with self.lock:
            self._cancel_locked(next_state='idle', next_message='')

    def start_load(self, model: str | None = None, *, force: bool = False) -> dict:
        cfg = self.owner.load()
        if not cfg.get('enabled') or not cfg.get('base_url'):
            raise APIError('먼저 설정 → 공급자 키에서 로컬 AI 서버를 활성화하세요.', 400)
        try:
            full_model, raw_model = self._normalize_target(model, cfg)
        except ValueError as exc:
            raise APIError(str(exc)) from None
        if not full_model:
            raise APIError('로딩할 로컬 모델을 선택하거나 카탈로그에 등록하세요.', 400)

        with self.lock:
            if not force and self.state == 'loading' and self.target_model.lower() == full_model.lower():
                return self._snapshot_locked(cfg, full_model)

        # Quick readiness check before sending a redundant load signal
        if not force:
            ok, items = self._probe_live(cfg, timeout=2.0)
            if ok:
                self._update_loaded_from_items(items)
                if _model_matches(raw_model, [m['raw_id'] for m in items]):
                    with self.lock:
                        self.state = 'ready'
                        self.target_model = full_model
                        self.error = ''
                        self.message = f'{raw_model} 이미 준비 완료 상태입니다.'
                        self.finished_at = time.monotonic()
                        return self._snapshot_locked(cfg, full_model)

        mode = cfg.get('loader_mode', 'ssh')
        if mode == 'ssh' and (not cfg.get('ssh_target') or not cfg.get('ssh_load_command')):
            raise APIError('SSH 대상과 모델 로드 명령을 설정 → 공급자 키 → 로컬 AI 서버에서 먼저 입력하세요.', 400)
        if mode == 'http' and not cfg.get('control_url'):
            raise APIError('HTTP 로드 제어 URL을 설정 → 공급자 키 → 로컬 AI 서버에서 먼저 입력하세요.', 400)

        with self.lock:
            self._cancel_locked(next_state='loading')
            gen = self.generation
            cancel_ev = threading.Event()
            self._cancel_event = cancel_ev
            self.target_model = full_model
            self.started_at = time.monotonic()
            self.finished_at = 0.0
            self.error = ''
            self.log_lines = []
            self.message = (
                f'V100 서버({cfg["ssh_target"]})로 {raw_model} SSH 로딩 신호 전송 중…'
                if mode == 'ssh'
                else (
                    f'V100 제어 API로 {raw_model} 로딩 신호 전송 중…'
                    if mode == 'http'
                    else f'{raw_model} 서버 준비 상태 대기 중…'
                )
            )
            t = threading.Thread(
                target=self._run_load_worker,
                args=(gen, cfg, full_model, raw_model, cancel_ev),
                daemon=True,
                name=f'local-ai-load-{gen}',
            )
            self._thread = t
            t.start()
            return self._snapshot_locked(cfg, full_model)

    def _run_load_worker(self, gen: int, cfg: dict, full_model: str, raw_model: str, cancel_ev: threading.Event):
        mode = cfg.get('loader_mode', 'ssh')
        timeout_sec = int(cfg.get('load_timeout_seconds') or 300)
        deadline = time.monotonic() + timeout_sec
        trigger_err = [None]
        trigger_done = threading.Event()
        api_key = self.owner.api_key()

        def trigger_ssh():
            try:
                remote_cmd = self._render_command(cfg['ssh_load_command'], raw_model)
                argv = self._build_ssh_argv(cfg, remote_cmd)
                proc = subprocess.Popen(
                    argv,
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.STDOUT,
                    text=True,
                    encoding='utf-8',
                    errors='replace',
                )
                with self.lock:
                    if gen != self.generation or cancel_ev.is_set():
                        proc.terminate()
                        return
                    self._proc = proc
                    self.message = f'SSH 로딩 신호 전송 완료 · V100에서 {raw_model} 준비 대기 중…'
                assert proc.stdout is not None
                try:
                    for line in proc.stdout:
                        if cancel_ev.is_set():
                            break
                        self._append_log(gen, line)
                finally:
                    try:
                        proc.stdout.close()
                    except OSError:
                        pass
                rc = proc.wait()
                with self.lock:
                    if self._proc is proc:
                        self._proc = None
                if rc != 0 and not cancel_ev.is_set():
                    with self.lock:
                        tail = self.log_lines[-1] if self.log_lines else ''
                    trigger_err[0] = f'SSH 로드 명령 실패 (종료 코드 {rc})' + (f': {tail}' if tail else '')
            except FileNotFoundError:
                trigger_err[0] = 'odyssey 호스트에서 ssh 실행 파일을 찾지 못했습니다.'
            except OSError as exc:
                trigger_err[0] = f'SSH 실행 오류: {exc}'
            finally:
                trigger_done.set()

        def trigger_http():
            try:
                payload = json.dumps({
                    'action': 'load',
                    'model': raw_model,
                    'full_model': full_model,
                    'base_url': cfg['base_url'],
                }, ensure_ascii=False).encode('utf-8')
                headers = {
                    'Content-Type': 'application/json',
                    'Accept': 'application/json',
                    'User-Agent': 'GPTLocalAgent/2.0',
                }
                if api_key:
                    headers['Authorization'] = 'Bearer ' + api_key
                req = request.Request(cfg['control_url'], data=payload, method='POST', headers=headers)
                opener = _build_opener()
                with opener.open(req, timeout=max(30, timeout_sec)) as resp:
                    raw_body = resp.read(65536).decode('utf-8', errors='replace')
                if raw_body.strip():
                    try:
                        parsed = json.loads(raw_body)
                        msg = parsed.get('message') or parsed.get('status') or ''
                        if msg:
                            self._append_log(gen, str(msg))
                    except ValueError:
                        self._append_log(gen, raw_body.strip()[:200])
                with self.lock:
                    if gen == self.generation and self.state == 'loading':
                        self.message = f'V100 로딩 신호 수신 완료 · {raw_model} 준비 대기 중…'
            except error.HTTPError as exc:
                detail = ''
                try:
                    detail = exc.read(1024).decode('utf-8', errors='replace').strip()[:200]
                except OSError:
                    pass
                exc.close()
                trigger_err[0] = f'V100 제어 API 오류 (HTTP {exc.code})' + (f': {detail}' if detail else '')
            except (error.URLError, OSError, TimeoutError):
                trigger_err[0] = f'V100 제어 API({cfg["control_url"]})에 연결하지 못했습니다. SSH 터널을 확인하세요.'
            finally:
                trigger_done.set()

        if mode == 'ssh':
            threading.Thread(target=trigger_ssh, daemon=True, name=f'local-ai-ssh-{gen}').start()
        elif mode == 'http':
            threading.Thread(target=trigger_http, daemon=True, name=f'local-ai-http-{gen}').start()
        else:
            trigger_done.set()

        # Poll inference endpoint until the requested model appears in /models
        while not cancel_ev.is_set():
            with self.lock:
                if gen != self.generation:
                    return
            if trigger_err[0]:
                # Before failing, check once whether the model actually came up anyway
                ok, items = self._probe_live(cfg, timeout=2.0)
                if ok and _model_matches(raw_model, [m['raw_id'] for m in items]):
                    self._update_loaded_from_items(items)
                    with self.lock:
                        if gen == self.generation:
                            self.state = 'ready'
                            self.error = ''
                            self.finished_at = time.monotonic()
                            self.message = f'{raw_model} 준비 완료 · 바로 입력할 수 있습니다.'
                    return
                with self.lock:
                    if gen == self.generation:
                        self.state = 'error'
                        self.error = trigger_err[0]
                        self.message = trigger_err[0]
                        self.finished_at = time.monotonic()
                return

            ok, items = self._probe_live(cfg, timeout=2.5)
            if ok:
                self._update_loaded_from_items(items)
                if _model_matches(raw_model, [m['raw_id'] for m in items]):
                    with self.lock:
                        if gen == self.generation:
                            self.state = 'ready'
                            self.error = ''
                            self.finished_at = time.monotonic()
                            self.message = f'{raw_model} 로딩 완료 · 바로 입력할 수 있습니다.'
                    return

            if time.monotonic() >= deadline:
                with self.lock:
                    if gen == self.generation:
                        self.state = 'error'
                        self.error = f'{raw_model} 로딩이 {timeout_sec}초 내에 완료되지 않았습니다.'
                        self.message = self.error
                        self.finished_at = time.monotonic()
                        proc = self._proc
                        self._proc = None
                        if proc is not None and proc.poll() is None:
                            try:
                                proc.terminate()
                            except OSError:
                                pass
                return

            cancel_ev.wait(self.poll_interval)

    def unload(self, model: str | None = None) -> dict:
        cfg = self.owner.load()
        if not cfg.get('enabled'):
            raise APIError('로컬 AI 서버가 비활성화되어 있습니다.', 400)
        mode = cfg.get('loader_mode', 'ssh')
        if not self._can_unload(cfg):
            raise APIError('설정에서 모델 언로드 명령 또는 제어 URL을 먼저 입력하세요.', 400)
        raw_model = strip_local_prefix(model or self.target_model or cfg.get('default_model') or '').strip()

        with self.lock:
            self._cancel_locked(next_state='unloading', next_message='V100 모델 언로드 신호 전송 중…')
            self.error = ''

        try:
            if mode == 'ssh':
                remote_cmd = self._render_command(cfg['ssh_unload_command'], raw_model)
                argv = self._build_ssh_argv(cfg, remote_cmd)
                res = subprocess.run(
                    argv,
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.STDOUT,
                    text=True,
                    encoding='utf-8',
                    errors='replace',
                    timeout=30,
                )
                if res.returncode != 0:
                    detail = (res.stdout or '').strip().splitlines()[-1] if (res.stdout or '').strip() else ''
                    raise APIError(f'SSH 언로드 명령 실패 (종료 코드 {res.returncode})' + (f': {detail[:180]}' if detail else ''), 502)
            elif mode == 'http':
                url = cfg.get('control_unload_url') or cfg['control_url']
                payload = json.dumps({'action': 'unload', 'model': raw_model}, ensure_ascii=False).encode('utf-8')
                headers = {
                    'Content-Type': 'application/json',
                    'Accept': 'application/json',
                    'User-Agent': 'GPTLocalAgent/2.0',
                }
                api_key = self.owner.api_key()
                if api_key:
                    headers['Authorization'] = 'Bearer ' + api_key
                req = request.Request(url, data=payload, method='POST', headers=headers)
                opener = _build_opener()
                try:
                    with opener.open(req, timeout=30) as resp:
                        resp.read(8192)
                except error.HTTPError as exc:
                    exc.close()
                    raise APIError(f'V100 언로드 API 오류 (HTTP {exc.code})', 502) from None
                except (error.URLError, OSError, TimeoutError):
                    raise APIError(f'V100 언로드 API({url})에 연결하지 못했습니다.', 502) from None
        except subprocess.TimeoutExpired:
            with self.lock:
                self.state = 'error'
                self.error = '언로드 명령이 30초 내에 완료되지 않았습니다.'
            raise APIError(self.error, 504) from None
        except APIError as exc:
            with self.lock:
                self.state = 'error'
                self.error = exc.message
            raise

        with self.lock:
            self.loaded_models = []
            self.last_probe_at = time.monotonic()
            self.state = 'unloaded'
            self.error = ''
            self.message = 'V100 모델을 언로드했습니다.'
        self.owner.reset()
        with self.lock:
            return self._snapshot_locked(cfg, self.target_model)


class LocalAIModels:
    """Persistent configuration, encrypted optional API key, /models discovery, and on-demand loader."""

    def __init__(self, data_dir: Path, key_store):
        self.path = Path(data_dir) / 'local-ai.json'
        self.key_store = key_store
        self.lock = threading.RLock()
        self.cache = None  # (timestamp, list[dict])
        self.loader = LocalModelLoader(self)

    def close(self):
        self.loader.close()

    def load(self):
        with self.lock:
            try:
                raw = json.loads(self.path.read_text(encoding='utf-8'))
                return validate_local_config(raw)
            except FileNotFoundError:
                return dict(DEFAULT_CONFIG)
            except (OSError, ValueError, APIError):
                return dict(DEFAULT_CONFIG)

    def available(self) -> bool:
        cfg = self.load()
        return bool(cfg.get('enabled') and cfg.get('base_url'))

    def api_key(self) -> str:
        if not self.key_store or not self.key_store.path.exists():
            return ''
        try:
            val = self.key_store.load()
            if val:
                register_secret(val)
            return val
        except APIError:
            return ''

    def public_settings(self):
        cfg = self.load()
        return {
            **cfg,
            'configured': self.available(),
            'has_api_key': bool(self.key_store and self.key_store.path.exists()),
            'loader': self.loader.status(probe=False),
        }

    def save(self, body):
        with self.lock:
            current = self.load()
            updated = validate_local_config(body, base=current)
            # Handle optional API key update/removal cleanly
            if body.get('remove_api_key') is True:
                if self.key_store:
                    self.key_store.delete()
            elif isinstance(body.get('api_key'), str) and body['api_key'].strip():
                key = body['api_key'].strip()
                if self.key_store:
                    self.key_store.save(key)
                    register_secret(key)
            private_write(self.path, json.dumps(updated, ensure_ascii=False, indent=2).encode('utf-8'))
            self.cache = None
            return self.public_settings()

    def delete(self):
        with self.lock:
            self.path.unlink(missing_ok=True)
            if self.key_store:
                self.key_store.delete()
            self.cache = None
            return self.public_settings()

    def reset(self):
        with self.lock:
            self.cache = None

    def _fetch_models_from(self, base_url: str, api_key: str = '', timeout: float = 10.0):
        url = _endpoint_url(base_url, '/models')
        headers = {'Accept': 'application/json', 'User-Agent': 'GPTLocalAgent/2.0'}
        if api_key:
            headers['Authorization'] = 'Bearer ' + api_key
        req = request.Request(url, headers=headers, method='GET')
        opener = _build_opener()
        start = time.monotonic()
        try:
            with opener.open(req, timeout=timeout) as resp:
                raw = resp.read(4_000_001)
        except error.HTTPError as exc:
            status = exc.code
            exc.close()
            if status in (401, 403):
                raise APIError('로컬 AI 서버 인증에 실패했습니다. API 키(Bearer 토큰)를 확인하세요.', status) from None
            raise APIError(f'로컬 AI 서버 /models 조회 오류 (HTTP {status}). Base URL을 확인하세요.', 502) from None
        except (error.URLError, OSError, TimeoutError) as exc:
            raise APIError(f'로컬 AI 서버({base_url})에 연결하지 못했습니다. SSH 터널과 서버 실행 상태를 확인하세요.', 502) from None
        latency_ms = int((time.monotonic() - start) * 1000)
        if len(raw) > 4_000_000:
            raise APIError('로컬 AI 서버의 모델 목록 응답이 너무 큽니다.', 502)
        try:
            payload = json.loads(raw.decode('utf-8'))
        except (ValueError, UnicodeError):
            raise APIError('로컬 AI 서버가 올바른 JSON을 반환하지 않았습니다.', 502) from None
        rows = payload.get('data') if isinstance(payload, dict) else (payload if isinstance(payload, list) else None)
        if not isinstance(rows, list):
            raise APIError('로컬 AI 서버 /models 응답 형식을 해석할 수 없습니다.', 502)
        found = []
        seen = set()
        for item in rows:
            raw_id = item.get('id') if isinstance(item, dict) else (item if isinstance(item, str) else None)
            if not isinstance(raw_id, str) or not raw_id.strip():
                continue
            clean_id = strip_local_prefix(raw_id.strip())
            full_id = LOCAL_PREFIX + clean_id
            try:
                validate_model(full_id)
            except ValueError:
                continue
            if full_id in seen:
                continue
            seen.add(full_id)
            entry = {'id': full_id, 'provider': 'local', 'raw_id': clean_id}
            # Preserve optional max_model_len / context_length if reported by vLLM / llama.cpp
            if isinstance(item, dict):
                ctx = item.get('max_model_len') or item.get('context_length') or (item.get('meta') or {}).get('n_ctx_train')
                if isinstance(ctx, int) and ctx >= 2048:
                    entry['context_window'] = ctx
            found.append(entry)
        return found, latency_ms

    def test_connection(self, body=None):
        current = self.load()
        cfg = validate_local_config(body, base=current) if isinstance(body, dict) and body else current
        key = ''
        if isinstance(body, dict) and isinstance(body.get('api_key'), str) and body['api_key'].strip():
            key = body['api_key'].strip()
        elif not (isinstance(body, dict) and body.get('remove_api_key')):
            key = self.api_key()
        models, latency_ms = self._fetch_models_from(cfg['base_url'], key, timeout=12.0)
        return {
            'ok': True,
            'base_url': cfg['base_url'],
            'latency_ms': latency_ms,
            'count': len(models),
            'models': models,
        }

    def _merge_catalog_items(self, cfg: dict, live_items: list[dict]) -> list[dict]:
        merged = []
        seen = set()
        for item in live_items:
            entry = dict(item, loaded=True)
            key = entry['id'].lower()
            if key not in seen:
                seen.add(key)
                merged.append(entry)
        for cat in cfg.get('catalog_models') or []:
            raw_id = cat['id']
            full_id = LOCAL_PREFIX + raw_id
            if full_id.lower() in seen:
                # Attach catalog context_window if server didn't report one
                if isinstance(cat.get('context_window'), int):
                    for m in merged:
                        if m['id'].lower() == full_id.lower() and 'context_window' not in m:
                            m['context_window'] = cat['context_window']
                continue
            seen.add(full_id.lower())
            entry = {'id': full_id, 'provider': 'local', 'raw_id': raw_id, 'loaded': False}
            if isinstance(cat.get('context_window'), int):
                entry['context_window'] = cat['context_window']
            merged.append(entry)
        if cfg.get('default_model'):
            dm_id = LOCAL_PREFIX + cfg['default_model']
            if dm_id.lower() not in seen:
                merged.insert(0, {'id': dm_id, 'provider': 'local', 'raw_id': cfg['default_model'], 'loaded': False})
        return merged

    def _store_live_cache(self, live_items: list[dict]):
        cfg = self.load()
        merged = self._merge_catalog_items(cfg, live_items)
        with self.lock:
            self.cache = (time.monotonic(), merged)

    def models(self, refresh=False):
        with self.lock:
            cfg = self.load()
            if not cfg.get('enabled') or not cfg.get('base_url'):
                return []
            if not refresh and self.cache and time.monotonic() - self.cache[0] < 300:
                return deepcopy(self.cache[1])
            self.cache = None
        probe_timeout = 3.5 if cfg.get('on_demand_load') else 10.0
        try:
            live_items, _ = self._fetch_models_from(cfg['base_url'], self.api_key(), timeout=probe_timeout)
        except APIError:
            if cfg.get('catalog_models') or cfg.get('default_model') or cfg.get('on_demand_load'):
                live_items = []
            else:
                raise
        items = self._merge_catalog_items(cfg, live_items)
        with self.lock:
            self.cache = (time.monotonic(), items)
        return deepcopy(items)

    def context_window(self, model=None) -> int:
        cfg = self.load()
        if model and self.cache:
            for item in self.cache[1]:
                if item['id'].lower() == model.lower() and isinstance(item.get('context_window'), int):
                    return item['context_window']
        if model:
            want = strip_local_prefix(model).lower()
            for cat in cfg.get('catalog_models') or []:
                if cat['id'].lower() == want and isinstance(cat.get('context_window'), int):
                    return cat['context_window']
        return int(cfg.get('context_window') or DEFAULT_CONFIG['context_window'])


# ---- Responses-shaped History <-> Chat Completions Conversion ----

def _convert_content(content):
    if isinstance(content, str):
        return content
    if not isinstance(content, list):
        return str(content or '')
    parts = []
    has_image = False
    for part in content:
        if not isinstance(part, dict):
            continue
        ptype = part.get('type')
        if ptype in ('input_text', 'output_text', 'text') and isinstance(part.get('text'), str):
            parts.append({'type': 'text', 'text': part['text']})
        elif ptype == 'input_image' and isinstance(part.get('image_url'), str):
            has_image = True
            parts.append({'type': 'image_url', 'image_url': {'url': part['image_url']}})
    if not parts:
        return ''
    if not has_image:
        return '\n'.join(p['text'] for p in parts)
    return parts


def history_to_chat_messages(history, instructions=''):
    """Convert Responses-shaped durable run history into OpenAI Chat Completions messages."""
    messages = []
    if instructions and instructions.strip():
        messages.append({'role': 'system', 'content': instructions.strip()})

    pending_calls = []

    def flush_calls():
        nonlocal pending_calls
        if not pending_calls:
            return
        # Attach tool_calls to preceding assistant message if it has no tool_calls yet, else emit assistant message
        if messages and messages[-1]['role'] == 'assistant' and not messages[-1].get('tool_calls'):
            messages[-1]['tool_calls'] = pending_calls
        else:
            messages.append({'role': 'assistant', 'content': '', 'tool_calls': pending_calls})
        pending_calls = []

    for item in history:
        if not isinstance(item, dict):
            continue
        itype = item.get('type')
        if itype in ('reasoning', 'anthropic_server', 'tool_search_call', 'tool_search_output'):
            continue
        if itype == 'function_call':
            pending_calls.append({
                'id': item.get('call_id') or ('call_' + str(uuid4())[:8]),
                'type': 'function',
                'function': {
                    'name': item.get('name', ''),
                    'arguments': item.get('arguments') if isinstance(item.get('arguments'), str) else json.dumps(item.get('arguments', {}), ensure_ascii=False),
                },
            })
            continue
        flush_calls()
        if itype == 'function_call_output':
            out = item.get('output', '')
            if not isinstance(out, str):
                out = json.dumps(out, ensure_ascii=False)
            messages.append({
                'role': 'tool',
                'tool_call_id': item.get('call_id', ''),
                'content': out,
            })
            continue
        role = item.get('role')
        if role == 'developer':
            text = _convert_content(item.get('content', ''))
            if isinstance(text, str) and text.strip():
                messages.append({'role': 'system', 'content': text})
        elif role == 'user':
            messages.append({'role': 'user', 'content': _convert_content(item.get('content', ''))})
        elif role == 'assistant':
            text = _convert_content(item.get('content', ''))
            messages.append({'role': 'assistant', 'content': text if isinstance(text, str) else ''})

    flush_calls()
    return messages


def convert_tools_for_chat_completions(tools):
    """Strip OpenAI-only strict/defer_loading fields into clean standard Chat Completions tools."""
    out = []
    for tool in tools or []:
        if not isinstance(tool, dict) or tool.get('type') != 'function':
            continue
        name = tool.get('name')
        if not isinstance(name, str) or not name:
            continue
        params = deepcopy(tool.get('parameters') or {'type': 'object', 'properties': {}})
        out.append({
            'type': 'function',
            'function': {
                'name': name,
                'description': str(tool.get('description') or '')[:1024],
                'parameters': params,
            },
        })
    return out


class _ThinkTagSplitter:
    """Incrementally routes <think>...</think> inline blocks to on_thinking and answer text to on_delta."""

    def __init__(self, on_delta, on_thinking):
        self.on_delta = on_delta
        self.on_thinking = on_thinking
        self.in_think = False
        self.buf = ''
        self.visible_parts = []

    def feed(self, chunk: str):
        if not chunk:
            return
        self.buf += chunk
        while self.buf:
            if not self.in_think:
                idx = self.buf.find('<think>')
                if idx >= 0:
                    before = self.buf[:idx]
                    if before:
                        self.visible_parts.append(before)
                        self.on_delta(before)
                    self.buf = self.buf[idx + 7:]
                    self.in_think = True
                    continue
                # Hold partial '<think>' prefix at tail
                keep = self._partial_suffix(self.buf, '<think>')
                emit = self.buf[:len(self.buf) - keep]
                if emit:
                    self.visible_parts.append(emit)
                    self.on_delta(emit)
                self.buf = self.buf[len(self.buf) - keep:]
                break
            else:
                idx = self.buf.find('</think>')
                if idx >= 0:
                    thought = self.buf[:idx]
                    if thought and self.on_thinking:
                        self.on_thinking(thought)
                    self.buf = self.buf[idx + 8:].lstrip('\r\n')
                    self.in_think = False
                    continue
                keep = self._partial_suffix(self.buf, '</think>')
                emit = self.buf[:len(self.buf) - keep]
                if emit and self.on_thinking:
                    self.on_thinking(emit)
                self.buf = self.buf[len(self.buf) - keep:]
                break

    def flush(self):
        if not self.buf:
            return
        if self.in_think:
            if self.on_thinking:
                self.on_thinking(self.buf)
        else:
            self.visible_parts.append(self.buf)
            self.on_delta(self.buf)
        self.buf = ''

    @staticmethod
    def _partial_suffix(text: str, tag: str) -> int:
        max_k = min(len(text), len(tag) - 1)
        for k in range(max_k, 0, -1):
            if text.endswith(tag[:k]):
                return k
        return 0


def _normalize_usage(raw_usage):
    if not isinstance(raw_usage, dict):
        return {}
    prompt_tok = raw_usage.get('prompt_tokens')
    if prompt_tok is None:
        prompt_tok = raw_usage.get('input_tokens')
    comp_tok = raw_usage.get('completion_tokens')
    if comp_tok is None:
        comp_tok = raw_usage.get('output_tokens')
    total_tok = raw_usage.get('total_tokens')
    normalized = {}
    if isinstance(prompt_tok, int) and prompt_tok >= 0:
        normalized['input_tokens'] = prompt_tok
    if isinstance(comp_tok, int) and comp_tok >= 0:
        normalized['output_tokens'] = comp_tok
    if isinstance(total_tok, int) and total_tok >= 0:
        normalized['total_tokens'] = total_tok
    elif 'input_tokens' in normalized and 'output_tokens' in normalized:
        normalized['total_tokens'] = normalized['input_tokens'] + normalized['output_tokens']
    details = raw_usage.get('prompt_tokens_details') or raw_usage.get('input_tokens_details')
    if isinstance(details, dict) and isinstance(details.get('cached_tokens'), int) and details['cached_tokens'] >= 0:
        normalized['input_tokens_details'] = {'cached_tokens': details['cached_tokens']}
    return token_usage(normalized)


def _collect_chat_completions(upstream, model_id, on_delta, cancelled, on_thinking=None):
    splitter = _ThinkTagSplitter(on_delta, on_thinking)
    tool_acc = {}  # index -> {'call_id', 'name', 'arguments_parts'}
    usage = {}
    response_id = None
    finish_reason = None
    content_type = upstream.headers.get('Content-Type', '')

    try:
        if 'text/event-stream' in content_type:
            for raw in read_events(upstream):
                if cancelled():
                    raise Cancelled()
                if raw == '[DONE]':
                    break
                try:
                    chunk = json.loads(raw)
                except ValueError:
                    continue
                if not isinstance(chunk, dict):
                    continue
                if chunk.get('error'):
                    msg = chunk['error'].get('message') if isinstance(chunk['error'], dict) else str(chunk['error'])
                    raise APIError('로컬 AI 서버 오류: ' + str(msg)[:300], 502)
                if chunk.get('id') and not response_id:
                    response_id = str(chunk['id'])
                if isinstance(chunk.get('usage'), dict):
                    usage = _normalize_usage(chunk['usage'])
                choices = chunk.get('choices') or []
                if not choices:
                    continue
                choice = choices[0]
                if choice.get('finish_reason'):
                    finish_reason = choice['finish_reason']
                delta = choice.get('delta') or {}
                reasoning = delta.get('reasoning_content') or delta.get('reasoning')
                if isinstance(reasoning, str) and reasoning and on_thinking:
                    on_thinking(reasoning)
                text = delta.get('content')
                if isinstance(text, str) and text:
                    splitter.feed(text)
                for tc in delta.get('tool_calls') or []:
                    if not isinstance(tc, dict):
                        continue
                    idx = tc.get('index', 0)
                    slot = tool_acc.setdefault(idx, {'call_id': '', 'name': '', 'arguments_parts': []})
                    if tc.get('id'):
                        slot['call_id'] = str(tc['id'])
                    fn = tc.get('function') or {}
                    if fn.get('name'):
                        slot['name'] += str(fn['name'])
                    if isinstance(fn.get('arguments'), str) and fn['arguments']:
                        slot['arguments_parts'].append(fn['arguments'])
        else:
            raw_bytes = upstream.read(8_000_001)
            if len(raw_bytes) > 8_000_000:
                raise APIError('로컬 AI 응답 크기 제한을 초과했습니다.', 502)
            payload = json.loads(raw_bytes.decode('utf-8'))
            if isinstance(payload, dict) and payload.get('error'):
                msg = payload['error'].get('message') if isinstance(payload['error'], dict) else str(payload['error'])
                raise APIError('로컬 AI 서버 오류: ' + str(msg)[:300], 502)
            response_id = str(payload.get('id') or '')
            usage = _normalize_usage(payload.get('usage'))
            choice = (payload.get('choices') or [{}])[0]
            finish_reason = choice.get('finish_reason')
            msg = choice.get('message') or {}
            reasoning = msg.get('reasoning_content') or msg.get('reasoning')
            if isinstance(reasoning, str) and reasoning and on_thinking:
                on_thinking(reasoning)
            if isinstance(msg.get('content'), str) and msg['content']:
                splitter.feed(msg['content'])
            for idx, tc in enumerate(msg.get('tool_calls') or []):
                fn = tc.get('function') or {}
                args_str = fn.get('arguments', '{}')
                if not isinstance(args_str, str):
                    args_str = json.dumps(args_str, ensure_ascii=False)
                tool_acc[idx] = {
                    'call_id': str(tc.get('id') or f'local_call_{idx}'),
                    'name': str(fn.get('name') or ''),
                    'arguments_parts': [args_str],
                }
    except (OSError, ValueError):
        if cancelled():
            raise Cancelled() from None
        raise

    splitter.flush()
    final_text = ''.join(splitter.visible_parts)

    items = []
    if final_text:
        items.append({
            'type': 'message',
            'role': 'assistant',
            'content': [{'type': 'output_text', 'text': final_text}],
        })

    calls = []
    for idx in sorted(tool_acc):
        slot = tool_acc[idx]
        name = slot['name'].strip()
        if not name:
            continue
        call_id = slot['call_id'] or f'local_call_{idx}_{str(uuid4())[:6]}'
        args_raw = ''.join(slot['arguments_parts']).strip() or '{}'
        try:
            parsed_args = json.loads(args_raw)
            if not isinstance(parsed_args, dict):
                raise ValueError('Tool arguments must be JSON object')
            args_raw = json.dumps(parsed_args, ensure_ascii=False)
        except ValueError:
            raise APIError(f'로컬 모델의 도구 인자 JSON이 완성되지 않았습니다 ({name}).', 502) from None
        fc_item = {
            'type': 'function_call',
            'call_id': call_id,
            'name': name,
            'arguments': args_raw,
        }
        items.append(fc_item)
        calls.append(fc_item)

    if finish_reason == 'length' and calls:
        raise APIError('로컬 모델이 최대 출력 토큰에 도달해 도구 호출이 잘렸습니다. 최대 출력 토큰을 늘려 보세요.', 422)
    if not final_text and not calls:
        raise APIError('로컬 AI 서버가 빈 응답을 반환했습니다.', 502)

    return {
        'id': response_id or ('local-' + str(uuid4())),
        'items': items,
        'calls': calls,
        'text': final_text,
        'model': model_id,
        'usage': usage,
    }


class LocalAITransport:
    """Transport executing runs against the configured OpenAI-compatible Local AI server."""

    def __init__(self, local_models: LocalAIModels):
        self.local_models = local_models

    def generate(self, history, config, tools, instructions, on_delta, cancelled, set_upstream,
                 purpose='tool_loop', on_retry=None, on_thinking=None):
        cfg = self.local_models.load()
        if not cfg.get('enabled') or not cfg.get('base_url'):
            raise APIError('먼저 설정 → 공급자 키에서 로컬 AI 서버를 활성화하고 주소를 저장하세요.', 401)
        if self.local_models.loader.is_loading_or_unloading():
            raise APIError('로컬 모델이 아직 V100에 로딩 중입니다. 준비 완료 후 다시 시도하세요.', 503)

        full_model = validate_model(config['model'])
        raw_model = strip_local_prefix(full_model)
        api_key = self.local_models.api_key()
        timeout = int(cfg.get('timeout_seconds') or 300)
        headers = {
            'Content-Type': 'application/json',
            'Accept': 'text/event-stream',
            'User-Agent': 'GPTLocalAgent/2.0',
        }
        if api_key:
            headers['Authorization'] = 'Bearer ' + api_key

        if cfg.get('api_mode') == 'responses':
            return self._generate_responses(
                cfg, full_model, raw_model, history, config, tools, instructions,
                headers, timeout, on_delta, cancelled, set_upstream, on_retry, on_thinking,
            )

        messages = history_to_chat_messages(history, instructions)
        compat_tools = convert_tools_for_chat_completions(tools) if cfg.get('enable_tools', True) else []

        body = {
            'model': raw_model,
            'messages': messages,
            'stream': True,
            'stream_options': {'include_usage': True},
            'max_tokens': int(config.get('max_output_tokens') or 4096),
        }
        if compat_tools:
            body['tools'] = compat_tools
        if cfg.get('send_reasoning_effort') and config.get('reasoning_effort') not in (None, 'default'):
            body['reasoning_effort'] = config['reasoning_effort']

        url = _endpoint_url(cfg['base_url'], '/chat/completions')
        opener = _build_opener()
        max_retries = len(RETRY_BACKOFFS)
        attempt = 0
        dropped_stream_options = False
        dropped_reasoning = False

        while True:
            if cancelled():
                raise Cancelled()
            emitted = [False]

            def tracked_delta(text):
                if text:
                    emitted[0] = True
                on_delta(text)

            payload = json.dumps(body, ensure_ascii=False).encode('utf-8')
            req = request.Request(url, data=payload, method='POST', headers=headers)
            try:
                try:
                    upstream = opener.open(req, timeout=timeout)
                except error.HTTPError as exc:
                    status = exc.code
                    retry_after = parse_retry_after(exc.headers)
                    err_text = ''
                    try:
                        err_text = exc.read(4096).decode('utf-8', errors='ignore')
                    except OSError:
                        pass
                    exc.close()
                    low = err_text.lower()
                    # Graceful compatibility fallback for engines rejecting stream_options or reasoning_effort
                    if status in (400, 422):
                        if not dropped_stream_options and 'stream_options' in body and ('stream_options' in low or 'extra_forbidden' in low or 'unrecognized' in low):
                            dropped_stream_options = True
                            body.pop('stream_options', None)
                            continue
                        if not dropped_reasoning and 'reasoning_effort' in body and ('reasoning' in low or 'extra_forbidden' in low or 'unrecognized' in low):
                            dropped_reasoning = True
                            body.pop('reasoning_effort', None)
                            continue
                    detail = ''
                    try:
                        parsed_err = json.loads(err_text)
                        if isinstance(parsed_err, dict):
                            eobj = parsed_err.get('error')
                            detail = (eobj.get('message') if isinstance(eobj, dict) else str(eobj or parsed_err.get('message') or ''))[:220]
                    except ValueError:
                        detail = err_text.strip()[:200]
                    note = {
                        400: '로컬 AI 서버가 요청을 거절했습니다.' + (f' ({detail})' if detail else ''),
                        401: '로컬 AI 서버 인증(API 키)에 실패했습니다.',
                        403: '로컬 AI 서버 접근 권한이 없습니다.',
                        404: f'로컬 AI 서버에서 모델({raw_model}) 또는 /chat/completions 경로를 찾지 못했습니다.',
                        429: '로컬 AI 서버 요청이 혼잡합니다.',
                    }.get(status, f'로컬 AI 서버 오류 (HTTP {status}).' + (f' {detail}' if detail else ''))
                    err = APIError(note, status if status in (400, 401, 403, 404, 429) else 502)
                    err.upstream_status = status
                    if retry_after is not None:
                        err.retry_after = retry_after
                    raise err from None
                except (error.URLError, OSError, TimeoutError):
                    err = APIError(f'로컬 AI 서버({cfg["base_url"]})에 연결하지 못했습니다. SSH 터널과 엔진 상태를 확인하세요.', 502)
                    err.transient = True
                    raise err from None

                set_upstream(upstream)
                try:
                    return _collect_chat_completions(
                        upstream, full_model, tracked_delta, cancelled,
                        on_thinking=on_thinking if config.get('show_thinking', True) else None,
                    )
                finally:
                    set_upstream(None)
                    upstream.close()
            except Cancelled:
                raise
            except (APIError, OSError, TimeoutError) as exc:
                status = getattr(exc, 'upstream_status', getattr(exc, 'status', 502))
                retryable = (
                    isinstance(exc, (OSError, TimeoutError))
                    or status in RETRYABLE_STATUSES
                    or getattr(exc, 'transient', False)
                )
                if not retryable or emitted[0] or attempt >= max_retries:
                    raise
                delay = retry_delay(attempt, exc)
                attempt += 1
                if on_retry:
                    on_retry(attempt, max_retries, delay, exc)
                sleep_cancellable(delay, cancelled)

    def _generate_responses(self, cfg, full_model, raw_model, history, config, tools, instructions,
                            headers, timeout, on_delta, cancelled, set_upstream, on_retry, on_thinking):
        replay = [item for item in history if item.get('type') != 'reasoning']
        body = {
            'model': raw_model,
            'input': replay,
            'stream': True,
            'store': False,
            'max_output_tokens': int(config.get('max_output_tokens') or 4096),
            'instructions': instructions,
        }
        if cfg.get('enable_tools', True) and tools:
            clean_tools = [
                {k: v for k, v in t.items() if k not in ('defer_loading',)}
                for t in tools if isinstance(t, dict) and t.get('type') == 'function'
            ]
            if clean_tools:
                body['tools'] = clean_tools
        url = _endpoint_url(cfg['base_url'], '/responses')
        opener = _build_opener()
        req = request.Request(url, data=json.dumps(body, ensure_ascii=False).encode('utf-8'), method='POST', headers=headers)
        try:
            upstream = opener.open(req, timeout=timeout)
        except error.HTTPError as exc:
            status = exc.code
            exc.close()
            raise APIError(f'로컬 AI 서버 /responses 오류 (HTTP {status}). Chat Completions 모드로 전환해 보세요.', 502) from None
        except (error.URLError, OSError, TimeoutError):
            raise APIError(f'로컬 AI 서버({cfg["base_url"]})에 연결하지 못했습니다.', 502) from None
        set_upstream(upstream)
        try:
            result = collect_response(upstream, on_delta, cancelled, on_thinking=on_thinking)
            result['model'] = full_model
            return result
        finally:
            set_upstream(None)
            upstream.close()
