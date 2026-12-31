"""Responses transport preserving replay items; partial calls never execute."""
import hashlib
import json
import socket
import time
from urllib import error, request
from uuid import uuid4

from config import reasoning_profile, validate_effort, validate_model
from provider import API_URL, APIError, output_text, read_events, terminal, token_usage
from runtime_paths import tls_context

RETRYABLE_STATUSES = frozenset((429, 500, 502, 503, 504, 529))
RETRY_BACKOFFS = (2.0, 5.0, 12.0)


class Cancelled(Exception):
    pass


def parse_retry_after(headers):
    if not headers:
        return None
    raw = headers.get('Retry-After') if hasattr(headers, 'get') else None
    if raw is None:
        return None
    try:
        delay = float(str(raw).strip())
    except ValueError:
        return None
    if delay <= 0:
        return None
    return min(60.0, max(0.5, delay))


def retry_delay(attempt_index, exc, backoffs=RETRY_BACKOFFS):
    hinted = getattr(exc, 'retry_after', None)
    base = backoffs[min(attempt_index, len(backoffs) - 1)]
    if isinstance(hinted, (int, float)) and hinted > 0:
        return min(60.0, max(base, float(hinted)))
    return base


def sleep_cancellable(seconds, cancelled):
    deadline = time.monotonic() + max(0.0, float(seconds))
    while True:
        if cancelled():
            raise Cancelled()
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return
        time.sleep(min(0.1, remaining))


class ResponsesTransport:
    def __init__(self, key_store):
        self.key_store = key_store

    def generate(self, history, config, tools, instructions, on_delta, cancelled, set_upstream,
                 purpose='tool_loop', on_retry=None, on_thinking=None):
        validate_model(config['model'])
        validate_effort(config['reasoning_effort'], config['model'])
        replay = [item for item in history
                  if item.get('type') != 'reasoning' or item.get('encrypted_content')]
        body = {'model':config['model'], 'input':replay, 'stream':True, 'store':False,
                'include':['reasoning.encrypted_content'],
                'max_output_tokens':config['max_output_tokens'], 'instructions':instructions}
        if config.get('chat_id'):
            cache_id = hashlib.sha256(config['chat_id'].encode()).hexdigest()[:32]
            body['prompt_cache_key'] = 'gpt-local:' + cache_id
        if tools:
            body['tools'] = tools
            if any(t.get('type') in ('function','custom') for t in tools):body['parallel_tool_calls'] = True
        if config['reasoning_effort'] != 'default':
            body['reasoning'] = {'effort':config['reasoning_effort']}
            if config.get('show_thinking') and config['reasoning_effort'] != 'none':
                body['reasoning']['summary'] = 'auto'
        elif config.get('show_thinking') and reasoning_profile(config['model']).get('levels'):
            body['reasoning'] = {'summary': 'auto'}
        key = self.key_store.load()
        payload = json.dumps(body, ensure_ascii=False).encode('utf-8')
        summary_fallback_used = False
        headers = {
            'Authorization':'Bearer '+key, 'Content-Type':'application/json',
            'Accept':'text/event-stream', 'User-Agent':'GPTLocalAgent/2.0',
        }
        class NoRedirect(request.HTTPRedirectHandler):
            def redirect_request(self, *args, **kwargs): return None
        opener = request.build_opener(request.ProxyHandler({}), NoRedirect(),request.HTTPSHandler(context=tls_context()))
        max_retries = len(RETRY_BACKOFFS)
        attempt = 0
        while True:
            if cancelled():
                raise Cancelled()
            emitted = [False]
            def tracked_delta(text):
                if text:
                    emitted[0] = True
                on_delta(text)
            req = request.Request(API_URL, data=payload, method='POST', headers=headers)
            try:
                try:
                    upstream = opener.open(req, timeout=180)
                except error.HTTPError as exc:
                    status = exc.code
                    retry_after = parse_retry_after(exc.headers)
                    err_body = ''
                    if status == 400 and not summary_fallback_used and isinstance(body.get('reasoning'), dict) and 'summary' in body['reasoning']:
                        try:
                            err_body = exc.read(4096).decode('utf-8', errors='ignore')
                        except OSError:
                            err_body = ''
                    exc.close()
                    if status == 400 and not summary_fallback_used and isinstance(body.get('reasoning'), dict) and 'summary' in body['reasoning']:
                        low_body = err_body.lower()
                        if any(tok in low_body for tok in ('summary', 'verified', 'reasoning')):
                            summary_fallback_used = True
                            body['reasoning'].pop('summary', None)
                            if not body['reasoning']:
                                body.pop('reasoning', None)
                            payload = json.dumps(body, ensure_ascii=False).encode('utf-8')
                            continue
                    note = {400:'모델·추론 수준·도구 또는 문맥 설정을 확인하세요.',401:'API 키 인증에 실패했습니다.',
                            403:'모델 또는 도구 접근 권한이 없습니다.',404:'모델을 사용할 수 없습니다.',429:'API 요청 한도·크레딧을 확인하세요.'}.get(status,'모델 서버에 연결하지 못했습니다.')
                    err = APIError(note, status if status in (400,401,403,404,429) else 502)
                    err.upstream_status = status
                    if retry_after is not None:
                        err.retry_after = retry_after
                    raise err from None
                except (OSError, TimeoutError):
                    err = APIError('모델 서버에 연결하지 못했습니다.', 502)
                    err.transient = True
                    raise err from None
                set_upstream(upstream)
                try:
                    return collect_response(upstream, tracked_delta, cancelled, on_thinking=on_thinking)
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
                has_receipt = bool(getattr(exc, 'receipt', None))
                if not retryable or emitted[0] or has_receipt or attempt >= max_retries:
                    raise
                delay = retry_delay(attempt, exc)
                attempt += 1
                if on_retry:
                    on_retry(attempt, max_retries, delay, exc)
                sleep_cancellable(delay, cancelled)


def collect_response(upstream, on_delta, cancelled, on_thinking=None):
    text_parts, captured = [], {}
    complete = None
    saw_thinking_delta = False
    thinking_parts = 0
    try:
        if 'text/event-stream' in upstream.headers.get('Content-Type',''):
            for raw in read_events(upstream):
                if cancelled(): raise Cancelled()
                if raw == '[DONE]': break
                event = json.loads(raw); kind = event.get('type')
                if kind in ('response.output_text.delta','response.refusal.delta'):
                    value=event.get('delta','')
                    if not isinstance(value,str): raise APIError('응답 텍스트 형식 오류입니다.',502)
                    text_parts.append(value)
                    if sum(map(len,text_parts))>2_000_000: raise APIError('응답 크기 제한을 초과했습니다.',502)
                    if value: on_delta(value)
                elif kind == 'response.reasoning_summary_part.added' and on_thinking:
                    if thinking_parts > 0:
                        on_thinking('\n\n')
                    thinking_parts += 1
                elif kind == 'response.reasoning_summary_text.delta' and on_thinking:
                    value = event.get('delta', '')
                    if isinstance(value, str) and value:
                        saw_thinking_delta = True
                        on_thinking(value)
                elif kind == 'response.output_item.done':
                    item = event.get('item', {})
                    captured[event.get('output_index',len(captured))] = item
                    if on_thinking and not saw_thinking_delta and isinstance(item, dict) and item.get('type') == 'reasoning':
                        summaries = [s.get('text', '') for s in (item.get('summary') or [])
                                     if isinstance(s, dict) and isinstance(s.get('text'), str) and s.get('text')]
                        if summaries:
                            on_thinking('\n\n'.join(summaries))
                elif kind in ('response.completed','response.incomplete'):
                    complete=event.get('response',{}); break
                elif kind in ('error','response.failed'):
                    raise APIError('모델이 실행 중 오류를 반환했습니다.',502)
        else:
            data=upstream.read(8_000_001)
            if len(data)>8_000_000: raise APIError('응답 크기 제한을 초과했습니다.',502)
            complete=json.loads(data)
    except (OSError, ValueError):
        if cancelled(): raise Cancelled() from None
        raise
    if not isinstance(complete,dict):
        if cancelled(): raise Cancelled()
        raise APIError('모델 연결이 완료 전에 끊겼습니다.',502)
    try:
        if cancelled():raise Cancelled()
        return validate_response(complete,captured,text_parts,on_delta)
    except (APIError,ValueError,Cancelled) as exc:
        usage=complete.get('usage')
        if complete.get('id') and isinstance(usage,dict):
            exc.receipt={'id':complete['id'],'model':complete.get('model'),'usage':token_usage(usage)}
        raise


def validate_response(complete,captured,text_parts,on_delta):
    done=terminal(complete)
    if done['finish_reason'] != 'stop':
        raise APIError('응답 한도에 도달했습니다. 미완료 도구는 실행하지 않았습니다. 출력 토큰 또는 문맥을 확인하세요.',422)
    items=complete.get('output') or [captured[k] for k in sorted(captured)]
    if not isinstance(items,list) or any(not isinstance(item,dict) for item in items):
        raise APIError('모델 출력 항목 형식이 올바르지 않습니다.',502)
    calls=[]; seen=set()
    for item in items:
        if item.get('type')=='function_call':
            if item.get('status') not in (None,'completed'):
                raise APIError('완성되지 않은 도구 호출입니다.',502)
            if not all(isinstance(item.get(k),str) and item[k] for k in ('call_id','name','arguments')):
                raise APIError('도구 호출 형식이 올바르지 않습니다.',502)
            if item['call_id'] in seen: raise APIError('중복 도구 호출 ID입니다.',502)
            try:json.loads(item['arguments'])
            except ValueError:raise APIError('도구 인자 JSON이 완성되지 않았습니다.',502) from None
            seen.add(item['call_id']); calls.append(item)
    final_text=output_text({'output':items}) or ''.join(text_parts)
    if not text_parts and final_text: on_delta(final_text)
    if not calls and not final_text: raise APIError('모델이 답변이나 도구를 반환하지 않았습니다.',502)
    return {'id':complete.get('id') or 'local-'+str(uuid4()),'items':items,'calls':calls,
            'text':final_text,'model':done['model'],'usage':done['usage']}


def close_upstream(upstream):
    if not upstream: return
    try:
        sock = upstream.fp.raw._sock
        sock.shutdown(socket.SHUT_RDWR)
    except (AttributeError, OSError):
        pass
    try: upstream.close()
    except (OSError, ValueError): pass


class ProviderTransport:
    def __init__(self, openai_store, claude_models, local_models=None):
        from .anthropic import ClaudeTransport
        from .local_provider import LocalAITransport
        self.openai=ResponsesTransport(openai_store)
        self.anthropic=ClaudeTransport(claude_models) if claude_models is not None else None
        self.local=LocalAITransport(local_models) if local_models is not None else None

    def generate(self, history, config, tools, instructions, on_delta, cancelled, set_upstream,
                 purpose='tool_loop', on_retry=None, on_thinking=None):
        from config import provider_for
        provider=provider_for(config['model'])
        if provider == 'anthropic':
            if self.anthropic is None:
                raise APIError('Anthropic 공급자가 설정되지 않았습니다.', 401)
            transport = self.anthropic
        elif provider == 'local':
            if self.local is None:
                raise APIError('로컬 AI 서버가 설정되지 않았습니다.', 401)
            transport = self.local
        else:
            transport = self.openai
        result=transport.generate(history,config,tools,instructions,on_delta,cancelled,set_upstream,
                                  purpose,on_retry=on_retry,on_thinking=on_thinking)
        return dict(result,provider=provider)
