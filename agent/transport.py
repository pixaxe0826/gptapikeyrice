"""Responses transport preserving replay items; partial calls never execute."""
import hashlib
import json
import socket
from urllib import error, request
from uuid import uuid4

from config import validate_effort, validate_model
from provider import API_URL, APIError, output_text, read_events, terminal, token_usage
from runtime_paths import tls_context


class Cancelled(Exception):
    pass


class ResponsesTransport:
    def __init__(self, key_store):
        self.key_store = key_store

    def generate(self, history, config, tools, instructions, on_delta, cancelled, set_upstream, purpose='tool_loop'):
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
        key = self.key_store.load()
        req = request.Request(API_URL, data=json.dumps(body, ensure_ascii=False).encode('utf-8'), method='POST', headers={
            'Authorization':'Bearer '+key, 'Content-Type':'application/json', 'Accept':'text/event-stream', 'User-Agent':'GPTLocalAgent/2.0'})
        class NoRedirect(request.HTTPRedirectHandler):
            def redirect_request(self, *args, **kwargs): return None
        opener = request.build_opener(request.ProxyHandler({}), NoRedirect(),request.HTTPSHandler(context=tls_context()))
        try:
            upstream = opener.open(req, timeout=180)
        except error.HTTPError as exc:
            status = exc.code; exc.close()
            note = {400:'모델·추론 수준·도구 또는 문맥 설정을 확인하세요.',401:'API 키 인증에 실패했습니다.',
                    403:'모델 또는 도구 접근 권한이 없습니다.',404:'모델을 사용할 수 없습니다.',429:'API 요청 한도·크레딧을 확인하세요.'}.get(status,'모델 서버에 연결하지 못했습니다.')
            raise APIError(note, status if status in (400,401,403,404,429) else 502) from None
        except (OSError, TimeoutError):
            raise APIError('모델 서버에 연결하지 못했습니다.',502) from None
        set_upstream(upstream)
        try:
            return collect_response(upstream, on_delta, cancelled)
        finally:
            set_upstream(None)
            upstream.close()


def collect_response(upstream, on_delta, cancelled):
    text_parts, captured = [], {}
    complete = None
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
                elif kind == 'response.output_item.done':
                    captured[event.get('output_index',len(captured))] = event.get('item',{})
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
    def __init__(self, openai_store, claude_models):
        from .anthropic import ClaudeTransport
        self.openai=ResponsesTransport(openai_store)
        self.anthropic=ClaudeTransport(claude_models)

    def generate(self, history, config, tools, instructions, on_delta, cancelled, set_upstream, purpose='tool_loop'):
        from config import provider_for
        provider=provider_for(config['model'])
        transport=self.anthropic if provider=='anthropic' else self.openai
        result=transport.generate(history,config,tools,instructions,on_delta,cancelled,set_upstream,purpose)
        return dict(result,provider=provider)
