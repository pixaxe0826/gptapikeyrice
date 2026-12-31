"""Claude Messages adapter for the durable Responses-shaped run history."""
from copy import deepcopy
from http.client import HTTPException
import json
import re
import threading
import time
from urllib import error, request
from urllib.parse import quote, urlencode, urlsplit

from config import validate_model
from provider import APIError, read_events
from runtime_paths import tls_context
from .evidence import safe_url
from .files import redact, register_secret
from .store import encode
from .context import RUN_CONTEXT_PREFIX
from .transport import (
    Cancelled, RETRYABLE_STATUSES, RETRY_BACKOFFS,
    parse_retry_after, retry_delay, sleep_cancellable,
)

BASE = 'https://api.anthropic.com/v1'
VERSION = '2026-10-21'
EFFORTS = ('low','medium','high','xhigh','max')
BUDGETS = {'low':1024,'medium':4096,'high':8192}
THINKING_TYPES = ('thinking', 'redacted_thinking')


class ThinkingPrefixMismatch(APIError):
    def __init__(self, message_index, block_index):
        super().__init__('Claude의 이전 추론 기록이 현재 대화 구성과 일치하지 않습니다.', 400)
        self.position = message_index, block_index


def _classify_anthropic_400(exc):
    """Never journal or return raw provider error bodies; classify known 400 causes safely."""
    try:
        detail = json.loads(exc.read(8192))['error']
        if not isinstance(detail, dict):
            return None, None, None
        err_type = detail.get('type')
        message = detail.get('message')
        if not isinstance(message, str):
            return None, None, None
        if err_type == 'invalid_request_error':
            match = re.match(
                r'messages\.(\d{1,8})\.content\.(\d{1,8}): Invalid `signature` in `thinking` block\. '
                r'The block is bound to a different conversation\.', message)
            if match:
                return ThinkingPrefixMismatch(*map(int, match.groups())), 'thinking_mismatch', None
        low = message.lower()
        if any(tok in low for tok in ('tool_search', 'defer_loading', 'advanced-tool-use')):
            return None, 'tool_search', 'Claude 모델 또는 API 설정이 도구 검색(tool_search/defer_loading)을 지원하지 않습니다.'
        if 'cache_control' in low:
            return None, 'cache_control', 'Claude 프롬프트 캐시(cache_control) 설정이 도구·메시지 구성과 충돌했습니다.'
        if ('display' in low or 'summarized' in low) and ('thinking' in low or 'display' in low):
            return None, 'thinking_display', 'Claude 추론 요약 표시(display) 옵션이 현재 모델·대화 구성과 맞지 않습니다.'
        if any(tok in low for tok in ('prompt is too long', 'too many tokens', 'maximum context length')):
            return None, 'context_length', 'Claude 입력 문맥이 모델 한도를 초과했습니다. 대화를 나누거나 첨부 크기를 줄이세요.'
        if 'input_schema' in low or re.search(r'\btools\.\d+\b', low):
            return None, 'tools', 'Claude 도구 스키마 설정을 확인하세요.'
    except (OSError, HTTPException, ValueError, KeyError, TypeError):
        pass
    return None, None, None


class NoRedirect(request.HTTPRedirectHandler):
    def redirect_request(self,*args,**kwargs):
        return None


def open_request(key,path,body=None,timeout=25):
    req=request.Request(BASE+path,data=encode(body).encode() if body is not None else None,
        headers={'Authorization':'Bearer '+key,'anthropic-version':VERSION,'Content-Type':'application/json',
                 'Accept':'text/event-stream' if body is not None else 'application/json',
                 'User-Agent':'GPTLocalAgent/2.0'})
    opener=request.build_opener(request.ProxyHandler({}),NoRedirect(),request.HTTPSHandler(context=tls_context()))
    try:
        return opener.open(req,timeout=timeout)
    except error.HTTPError as exc:
        status=exc.code
        retry_after = parse_retry_after(exc.headers)
        mismatch, error_category, safe_hint = None, None, None
        try:
            if status == 400 and path == '/messages':
                mismatch, error_category, safe_hint = _classify_anthropic_400(exc)
        finally:
            exc.close()
        if mismatch:
            raise mismatch from None
        messages={400:safe_hint or 'Claude 모델, 문맥 또는 도구 설정을 확인하세요.',401:'Anthropic API 키를 확인하세요.',
                  403:'이 Claude 모델 또는 도구에 접근할 수 없습니다.',404:'Claude 모델을 찾을 수 없습니다.',
                  429:'Anthropic 요청 한도 또는 크레딧을 확인하세요.',529:'Anthropic 서비스가 혼잡합니다.'}
        err = APIError(messages.get(status,'Anthropic API 요청이 실패했습니다.'),status)
        err.upstream_status = status
        if error_category:
            err.error_category = error_category
        if retry_after is not None:
            err.retry_after = retry_after
        raise err from None
    except (OSError,TimeoutError):
        err = APIError('Anthropic API에 연결하지 못했습니다.',502)
        err.transient = True
        raise err from None


def read_object(key,path):
    with open_request(key,path) as response:
        data=response.read(4_000_001)
    try:
        if len(data)>4_000_000:raise ValueError()
        result=json.loads(data)
        if not isinstance(result,dict):raise ValueError()
        return result
    except (ValueError,UnicodeError):
        raise APIError('Anthropic 모델 응답을 읽지 못했습니다.',502) from None


class ClaudeModels:
    def __init__(self,key_store):
        self.store=key_store
        self.lock=threading.RLock()
        self.expires=0
        self.catalog={}

    def available(self):
        return self.store.path.exists()

    def key(self):
        if not self.available():
            raise APIError('설정에서 Anthropic API 키를 저장하세요.',401)
        key=self.store.load()
        register_secret(key)
        return key

    def reset(self):
        with self.lock:
            self.expires=0
            self.catalog.clear()

    def models(self,refresh=False):
        with self.lock:
            if refresh or time.monotonic()>=self.expires:
                key=self.key()
                catalog,cursor={},None
                for _ in range(20):
                    params={'limit':100}
                    if cursor:params['after_id']=cursor
                    page=read_object(key,'/models?'+urlencode(params))
                    for model in page.get('data',[]):
                        if model.get('id') and model.get('lifecycle')!='retired':
                            catalog[model['id']]=model
                    next_cursor=page.get('last_id')
                    if not page.get('has_more') or not next_cursor or next_cursor==cursor:break
                    cursor=next_cursor
                self.catalog=catalog
                self.expires=time.monotonic()+300
            return list(self.catalog.values())

    def details(self,model):
        with self.lock:
            if self.expires<=time.monotonic() or model not in self.catalog:
                if self.expires<=time.monotonic():self.models()
                if model not in self.catalog:
                    self.catalog[model]=read_object(self.key(),'/models/'+quote(model,safe=''))
            return self.catalog[model]


def profile(details):
    capabilities=details.get('capabilities') or {}
    effort=capabilities.get('effort') or {}
    thinking=(capabilities.get('thinking') or {}).get('types') or {}
    modes={mode for mode,value in thinking.items() if value.get('supported') is True}
    levels=[level for level in EFFORTS if (effort.get(level) or {}).get('supported') is True]
    if not levels and 'enabled' in modes:
        levels=list(BUDGETS)
    if 'disabled' in modes:
        levels.insert(0,'none')
    return {'known':bool(capabilities),'levels':levels},modes,effort


def thinking_config(details,effort,max_tokens,show_thinking=False):
    if effort=='default':return {}
    public,modes,native=profile(details)
    if effort not in public['levels']:
        raise APIError('선택한 Claude 모델에서 지원되는 추론 수준을 선택하세요.')
    if effort=='none':
        return {'thinking':{'type':'disabled'}}
    display = 'summarized' if show_thinking else 'omitted'
    if (native.get(effort) or {}).get('supported') is True:
        options={'output_config':{'effort':effort}}
        if 'adaptive' in modes:options['thinking']={'type':'adaptive','display':display}
        return options
    budget=min(BUDGETS[effort],max_tokens-1)
    if budget<1024:raise APIError('Claude 확장 추론에는 1,024개보다 많은 출력 토큰이 필요합니다.')
    return {'thinking':{'type':'enabled','budget_tokens':budget,'display':display}}


def text_block(text):
    return {'type':'text','text':text}


def message_part(part):
    kind=part.get('type')
    if kind in ('text','input_text','output_text','refusal'):
        text=part.get('text') or part.get('refusal')
        return text_block(text) if text else None
    if kind!='input_image':
        return None
    url=part.get('image_url','')
    match=re.fullmatch(r'data:(image/(?:jpeg|png|gif|webp));base64,([A-Za-z0-9+/=\r\n]+)',url)
    if match:
        media,data=match.groups()
        return {'type':'image','source':{'type':'base64','media_type':media,'data':data}}
    if urlsplit(url).scheme=='https':
        return {'type':'image','source':{'type':'url','url':url}}
    raise APIError('Claude가 지원하는 PNG, JPEG, GIF 또는 WebP 이미지를 선택하세요.')


def messages_for(history):
    messages=[]

    def append(role,blocks):
        if not blocks:return
        if messages and messages[-1]['role']==role:
            current=messages[-1]['content']
            for block in blocks:
                if block['type']=='tool_result':
                    index=next((i for i,b in enumerate(current) if b['type']!='tool_result'),len(current))
                    current.insert(index,block)
                else:current.append(block)
        else:
            messages.append({'role':role,'content':blocks})

    for item in history:
        kind=item.get('type')
        if item.get('anthropic_block'):
            append('assistant',[deepcopy(item['anthropic_block'])])
        elif kind=='function_call':
            append('assistant',[{'type':'tool_use','id':item['call_id'],'name':item['name'],
                                 'input':json.loads(item['arguments'])}])
        elif kind=='function_call_output':
            output=item.get('output','')
            try:
                detail=json.loads(output)
            except ValueError:
                detail={}
            failed=isinstance(detail,dict) and (bool(detail.get('error')) or detail.get('status') in ('failed','blocked'))
            append('user',[{'type':'tool_result','tool_use_id':item['call_id'],'content':output,'is_error':failed}])
        elif item.get('role') in ('user','assistant','developer'):
            content=item.get('content','')
            if isinstance(content,str):
                blocks=[text_block(content)] if content.strip() else []
            else:
                blocks=[block for part in content if (block:=message_part(part)) is not None]
            append('user' if item['role'] == 'developer' else item['role'],blocks)
    if not messages or messages[0]['role']!='user':
        messages.insert(0,{'role':'user','content':[text_block('Continue the recorded task.')]})
    return messages


def repaired_history(history, messages, position):
    # Anthropic's prefix check binds thinking to tools, system and earlier messages.
    # Keep the valid prefix, omit the rejected block and all subsequent thinking.
    # https://platform.claude.com/docs/en/api/errors
    mi, bi = position
    if mi >= len(messages) or bi >= len(messages[mi]['content']):
        return None
    if messages[mi]['content'][bi]['type'] not in THINKING_TYPES:
        return None
    # messages_for merges adjacent roles, but preserves thinking order.
    keep = sum(block['type'] in THINKING_TYPES
               for i, message in enumerate(messages[:mi+1])
               for j, block in enumerate(message['content']) if (i, j) < position)
    result = []
    for item in history:
        if (item.get('anthropic_block') or {}).get('type') in THINKING_TYPES:
            if not keep:
                continue
            keep -= 1
        result.append(item)
    return result


def tools_for(tools):
    output=[]
    for tool in tools:
        if tool.get('type')=='web_search':
            output.append({'type':'web_search_20250305','name':'web_search','max_uses':5})
        elif tool.get('type')=='tool_search':
            output.append({'type':'tool_search_tool_bm25_20251119', 'name':'tool_search_tool_bm25'})
        elif tool.get('type')=='function':
            definition = {'name':tool['name'],'description':tool.get('description',''),
                          'input_schema':tool['parameters']}
            if tool.get('defer_loading'):
                definition['defer_loading'] = True
            output.append(definition)
    return output


def cached_request(body):
    """Mark stable Claude prompt boundaries and advance the conversation breakpoint."""
    payload = deepcopy(body)
    marker = {'type': 'ephemeral'}
    if payload.get('tools'):
        # Anthropic forbids cache_control on tools with defer_loading=True; prefer the last
        # standard non-deferred tool so server tool_search entries never reject caching.
        non_deferred = [tool for tool in payload['tools'] if not tool.get('defer_loading')]
        cacheable_tool = next(
            (tool for tool in reversed(non_deferred)
             if not str(tool.get('type', '')).startswith('tool_search_tool_')),
            non_deferred[-1] if non_deferred else None,
        )
        if cacheable_tool is not None:
            cacheable_tool['cache_control'] = marker
    if payload.get('system'):
        payload['system'] = [dict(text_block(payload['system']), cache_control=marker)]
    messages = payload['messages']
    blocks = [block for message in messages for block in message['content']]
    context = next((block for block in blocks if block['type'] == 'text'
                    and block['text'].startswith(RUN_CONTEXT_PREFIX)), None)
    if context is not None:
        context['cache_control'] = marker
    tail = next((block for block in reversed(blocks)
                 if block['type'] in ('text', 'tool_result', 'tool_use', 'image')), None)
    if tail is not None:
        tail['cache_control'] = marker
    return payload


def usage_for(value):
    usage = {}
    components = ('input_tokens', 'cache_creation_input_tokens', 'cache_read_input_tokens')
    counts = {key: value[key] for key in components + ('output_tokens',)
              if type(value.get(key)) is int and value[key] >= 0}
    if 'input_tokens' in counts:
        usage['input_tokens'] = sum(counts.get(key, 0) for key in components)
    if 'output_tokens' in counts:
        usage['output_tokens'] = counts['output_tokens']
    if len(usage) == 2:
        usage['total_tokens'] = sum(usage.values())
    for key in components[1:]:
        if key in counts:
            usage[key] = counts[key]
    if value.get('server_tool_use') is not None:
        usage['server_tool_use'] = value['server_tool_use']
    return usage


def make_receipt(message):
    return {'id':message['id'],'model':message.get('model'),'provider':'anthropic',
            'usage':usage_for(message.get('usage') or {})}


def collect(upstream,on_delta,cancelled,on_thinking=None):
    message={}
    blocks={}
    pending=set()
    json_args={}
    emitted=0
    try:
        for raw in read_events(upstream):
            if cancelled():raise Cancelled()
            event=json.loads(raw)
            kind=event.get('type')
            if kind=='message_start':
                message=dict(event['message'])
            elif kind=='content_block_start':
                index=event['index'];blocks[index]=dict(event['content_block']);pending.add(index)
                if blocks[index].get('type')=='text' and blocks[index].get('text'):
                    emitted+=len(blocks[index]['text'])
                    on_delta(redact(blocks[index]['text']))
                elif blocks[index].get('type')=='thinking' and blocks[index].get('thinking') and on_thinking:
                    on_thinking(redact(blocks[index]['thinking']))
            elif kind=='content_block_delta':
                index=event['index'];block=blocks[index];delta=event['delta'];delta_type=delta['type']
                fields={'text_delta':'text','thinking_delta':'thinking','signature_delta':'signature'}
                if delta_type in fields:
                    field=fields[delta_type]
                    value=delta.get(field,'')
                    block[field]=block.get(field,'')+value
                    if field=='text':
                        emitted+=len(value)
                        if emitted>2_000_000:raise APIError('Claude 응답이 너무 큽니다.',502)
                        on_delta(redact(value))
                    elif field=='thinking' and value and on_thinking:
                        on_thinking(redact(value))
                elif delta_type=='input_json_delta':
                    json_args.setdefault(index,[]).append(delta['partial_json'])
                elif delta_type=='citations_delta':
                    if not block.get('citations'):block['citations']=[]
                    block['citations'].append(delta['citation'])
            elif kind=='content_block_stop':
                index=event['index'];pending.discard(index)
                if index in json_args:blocks[index]['input']=json.loads(''.join(json_args.pop(index)))
            elif kind=='message_delta':
                message.update(event.get('delta',{}))
                message['usage']=(message.get('usage') or {}) | (event.get('usage') or {})
            elif kind=='error':
                raise APIError('Claude가 스트림에서 오류를 반환했습니다.',502)
            elif kind=='message_stop':
                if not message.get('id') or pending or not message.get('stop_reason'):
                    raise APIError('Claude의 도구 호출이 완성되지 않았습니다.',502)
                message['content']=[blocks[i] for i in sorted(blocks)]
                return message
        if cancelled():raise Cancelled()
        raise APIError('Claude 연결이 완료 전에 끊겼습니다.',502)
    except (OSError,ValueError,KeyError,TypeError) as exc:
        if cancelled():raise Cancelled() from None
        failure=APIError('Claude 스트림을 읽지 못했습니다.',502)
        if message.get('id'):failure.receipt=make_receipt(message)
        raise failure from exc
    except (APIError,Cancelled) as exc:
        if message.get('id'):exc.receipt=make_receipt(message)
        raise


def normalize(message):
    receipt=make_receipt(message)
    stop=message['stop_reason']
    if stop not in ('end_turn','stop_sequence','tool_use'):
        status=422 if stop in ('max_tokens','model_context_window_exceeded','refusal') else 502
        failure=APIError('Claude 응답이 완료되지 않았습니다. 종료 사유: '+redact(stop),status)
        failure.receipt=receipt
        raise failure
    calls,items,text,seen=[],[],[],set()
    for block in message['content']:
        kind=block['type']
        if kind=='tool_use':
            call_id,name,arguments=block.get('id'),block.get('name'),block.get('input')
            if stop!='tool_use' or not call_id or call_id in seen or not name or not isinstance(arguments,dict):
                failure=APIError('Claude 도구 호출이 완성되지 않았습니다.',502)
                failure.receipt=receipt
                raise failure
            seen.add(call_id)
            call={'type':'function_call','status':'completed','call_id':call_id,'name':name,'arguments':encode(arguments)}
            calls.append(call);items.append(call)
        elif kind=='text':
            value=block.get('text','');text.append(value)
            annotations=[{'type':'url_citation','url':safe_url(citation.get('url','')),
                          'title':redact(citation.get('title') or '')}
                         for citation in block.get('citations') or [] if citation.get('type')=='web_search_result_location']
            items.append({'type':'message','role':'assistant','content':[dict(text_block(value),type='output_text',
                annotations=annotations)],'anthropic_block':block})
        elif kind in THINKING_TYPES:
            items.append({'type':'reasoning','anthropic_block':block})
        elif kind in ('server_tool_use','web_search_tool_result','tool_search_tool_result'):
            items.append({'type':'anthropic_server','anthropic_block':block})
    if stop=='tool_use' and not calls or not calls and not any(text):
        failure=APIError('Claude가 완성된 답변이나 도구를 반환하지 않았습니다.',502)
        failure.receipt=receipt
        raise failure
    return dict(receipt,items=items,calls=calls,text=''.join(text),stop_reason=stop)


def _strip_tool_search(tools):
    """Return a copy of Claude tools without tool_search server entries or defer_loading flags."""
    cleaned = []
    changed = False
    for tool in tools or []:
        if str(tool.get('type', '')).startswith('tool_search_tool_'):
            changed = True
            continue
        if tool.get('defer_loading'):
            item = dict(tool)
            item.pop('defer_loading', None)
            cleaned.append(item)
            changed = True
        else:
            cleaned.append(tool)
    return cleaned, changed


class ClaudeTransport:
    def __init__(self, models):
        self.models=models

    def generate(self,history,config,tools,instructions,on_delta,cancelled,set_upstream,
                 purpose='tool_loop',on_retry=None,on_thinking=None):
        model=validate_model(config['model'])
        key=self.models.key()
        details=self.models.details(model)
        limit=config['max_output_tokens']
        max_tokens=details.get('max_tokens')
        if type(max_tokens) is int and max_tokens>0:limit=min(limit,max_tokens)
        body={'model':model,'messages':messages_for(history),'max_tokens':limit,'stream':True,'system':instructions}
        body.update(thinking_config(details,config['reasoning_effort'],limit,show_thinking=bool(config.get('show_thinking'))))
        if tools:body['tools']=tools_for(tools)
        receipts=[]
        repaired = None
        tool_search_fallback_used = False
        display_fallback_used = False
        max_retries = len(RETRY_BACKOFFS)
        try:
            for _ in range(5):
                message = None
                attempt = 0
                while True:
                    if cancelled():raise Cancelled()
                    emitted = [False]
                    def tracked_delta(text):
                        if text:
                            emitted[0] = True
                        on_delta(text)
                    try:
                        upstream=open_request(key,'/messages',cached_request(body),timeout=180)
                        set_upstream(upstream)
                        try:
                            message=collect(upstream,tracked_delta,cancelled,on_thinking=on_thinking)
                        finally:
                            set_upstream(None)
                            upstream.close()
                        break
                    except Cancelled:
                        raise
                    except ThinkingPrefixMismatch as exc:
                        if receipts or repaired is not None:
                            raise  # Never restart a paused server tool or loop endlessly.
                        repaired = repaired_history(history, body['messages'], exc.position)
                        if repaired is None:
                            raise
                        body['messages'] = messages_for(repaired)
                        continue
                    except APIError as exc:
                        status = getattr(exc, 'upstream_status', exc.status)
                        category = getattr(exc, 'error_category', None)
                        has_receipt = bool(getattr(exc, 'receipt', None))
                        if status == 400 and not receipts and not emitted[0] and not has_receipt:
                            if category in ('tool_search', 'cache_control') and not tool_search_fallback_used and body.get('tools'):
                                stripped, changed = _strip_tool_search(body['tools'])
                                if changed:
                                    tool_search_fallback_used = True
                                    body['tools'] = stripped
                                    continue
                            if (category == 'thinking_display' and not display_fallback_used
                                    and isinstance(body.get('thinking'), dict)
                                    and body['thinking'].get('display') == 'summarized'):
                                display_fallback_used = True
                                body['thinking'] = dict(body['thinking'], display='omitted')
                                continue
                        retryable = status in RETRYABLE_STATUSES or getattr(exc, 'transient', False)
                        if not retryable or emitted[0] or has_receipt or attempt >= max_retries:
                            raise
                        delay = retry_delay(attempt, exc)
                        attempt += 1
                        if on_retry:
                            on_retry(attempt, max_retries, delay, exc)
                        sleep_cancellable(delay, cancelled)
                if message['stop_reason']!='pause_turn':
                    result=normalize(message)
                    if repaired is not None:
                        # The runner persists this active replay for subsequent rounds.
                        # Earlier runs and original response_items stay untouched.
                        history[:] = repaired
                    result['additional_receipts']=receipts
                    return result
                receipts.append(make_receipt(message))
                body['messages'].append({'role':'assistant','content':message['content']})
            raise APIError('Claude 서버 도구가 여러 번 일시 정지했습니다.',502)
        except Exception as exc:
            if receipts:exc.additional_receipts=receipts
            raise
