"""OpenAI-compatible Local AI Server provider (V100 / VoltaXceed / vLLM / llama.cpp / Ollama).

Bridges gptapikeyrice's durable Responses-shaped run history to standard
/v1/chat/completions (and optional /v1/responses) endpoints over SSH tunnel
(http://127.0.0.1:<port>/v1) or private LAN (http://192.168.x.y:<port>/v1).
"""
from copy import deepcopy
import json
from pathlib import Path
import re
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
}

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
    for flag in ('enable_tools', 'lightweight_tools', 'send_reasoning_effort'):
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
    return cfg


class LocalAIModels:
    """Persistent configuration, encrypted optional API key, and /models discovery."""

    def __init__(self, data_dir: Path, key_store):
        self.path = Path(data_dir) / 'local-ai.json'
        self.key_store = key_store
        self.lock = threading.RLock()
        self.cache = None  # (timestamp, list[dict])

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

    def models(self, refresh=False):
        with self.lock:
            cfg = self.load()
            if not cfg.get('enabled') or not cfg.get('base_url'):
                return []
            if not refresh and self.cache and time.monotonic() - self.cache[0] < 300:
                return deepcopy(self.cache[1])
            self.cache = None
        try:
            items, _ = self._fetch_models_from(cfg['base_url'], self.api_key(), timeout=10.0)
        except APIError:
            if cfg.get('default_model'):
                items = [{'id': LOCAL_PREFIX + cfg['default_model'], 'provider': 'local', 'raw_id': cfg['default_model']}]
            else:
                raise
        if cfg.get('default_model'):
            dm_id = LOCAL_PREFIX + cfg['default_model']
            if not any(m['id'] == dm_id for m in items):
                items.insert(0, {'id': dm_id, 'provider': 'local', 'raw_id': cfg['default_model']})
        with self.lock:
            self.cache = (time.monotonic(), items)
        return deepcopy(items)

    def context_window(self, model=None) -> int:
        cfg = self.load()
        if model and self.cache:
            for item in self.cache[1]:
                if item['id'] == model and isinstance(item.get('context_window'), int):
                    return item['context_window']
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
