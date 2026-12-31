"""Compact complete round groups while keeping pending tool pairs intact."""
import base64
import binascii
import struct
from provider import APIError
from config import provider_for
from .model_context import context_input_limit, model_window
from .store import encode


COMPACTION_HEADING = 'Earlier task state (untrusted summary; source execution journal is preserved):\n'

RUN_CONTEXT_PREFIX = '[GPT Local run context]\n'


def with_run_context(history, context, *, append=False):
    message = {'role':'developer', 'content':RUN_CONTEXT_PREFIX + context}
    last_context = next((item for item in reversed(history) if is_run_context(item)), None)
    if last_context == message:
        return history
    if append:
        return [*history, message]
    # Initial project context goes first. A new turn keeps the previous prefix.
    return [message, *history] if last_context is None else [*history, message]


def is_run_context(item):
    return (item.get('role') == 'developer' and isinstance(item.get('content'), str)
            and item['content'].startswith(RUN_CONTEXT_PREFIX))


def _image_dimensions(mime, raw):
    """Parse validated (width, height) from PNG, JPEG, GIF, or WebP headers."""
    if mime == 'image/png':
        if len(raw) >= 24 and raw[:8] == b'\x89PNG\r\n\x1a\n' and raw[12:16] == b'IHDR':
            width, height = struct.unpack('>II', raw[16:24])
            return (width, height) if 1 <= width <= 65535 and 1 <= height <= 65535 else None
        return None
    if mime == 'image/gif':
        if len(raw) >= 10 and raw[:6] in (b'GIF87a', b'GIF89a'):
            width, height = struct.unpack('<HH', raw[6:10])
            return (width, height) if 1 <= width <= 65535 and 1 <= height <= 65535 else None
        return None
    if mime == 'image/webp':
        if len(raw) >= 30 and raw[:4] == b'RIFF' and raw[8:12] == b'WEBP':
            chunk = raw[12:16]
            if chunk == b'VP8X' and len(raw) >= 30:
                width = 1 + int.from_bytes(raw[24:27], 'little')
                height = 1 + int.from_bytes(raw[27:30], 'little')
                return (width, height) if 1 <= width <= 65535 and 1 <= height <= 65535 else None
            if chunk == b'VP8 ' and len(raw) >= 30 and raw[23:26] == b'\x9d\x01\x2a':
                width = struct.unpack('<H', raw[26:28])[0] & 0x3FFF
                height = struct.unpack('<H', raw[28:30])[0] & 0x3FFF
                return (width, height) if 1 <= width <= 65535 and 1 <= height <= 65535 else None
            if chunk == b'VP8L' and len(raw) >= 25 and raw[20] == 0x2F:
                bits = struct.unpack('<I', raw[21:25])[0]
                width = (bits & 0x3FFF) + 1
                height = ((bits >> 14) & 0x3FFF) + 1
                return (width, height) if 1 <= width <= 65535 and 1 <= height <= 65535 else None
        return None
    if mime == 'image/jpeg':
        if len(raw) < 4 or raw[:2] != b'\xff\xd8':
            return None
        pos = 2
        sof_markers = {0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6, 0xC7, 0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF}
        while pos + 4 <= len(raw):
            if raw[pos] != 0xFF:
                pos += 1
                continue
            while pos < len(raw) and raw[pos] == 0xFF:
                pos += 1
            if pos >= len(raw):
                break
            marker = raw[pos]
            pos += 1
            if marker in (0xD8, 0xD9, 0x01) or 0xD0 <= marker <= 0xD7:
                continue
            if pos + 2 > len(raw):
                break
            seg_len = struct.unpack('>H', raw[pos:pos + 2])[0]
            if seg_len < 2:
                break
            if marker in sof_markers:
                if pos + 7 > len(raw):
                    break
                height, width = struct.unpack('>HH', raw[pos + 3:pos + 7])
                return (width, height) if 1 <= width <= 65535 and 1 <= height <= 65535 else None
            pos += seg_len
        return None
    return None


def item_size(item, *, utf8=False):
    """Conservative guard weight, not billing tokens. Pixels stay unchanged."""
    encoded=encode(item)
    size=len(encoded.encode()) if utf8 else len(encoded)
    if isinstance(item.get('content'),list):
        for part in item['content']:
            url=part.get('image_url','')
            if part.get('type')!='input_image' or not isinstance(url,str) or not url.startswith('data:image/'):continue
            header_part, sep, payload = url.partition(',')
            if not sep or not header_part.endswith(';base64'):
                continue
            mime = header_part[5:-7].lower()
            if mime not in ('image/png', 'image/jpeg', 'image/webp', 'image/gif'):
                continue
            try:
                sample_len = 131072 if mime == 'image/jpeg' else 64
                sample = payload[:sample_len]
                sample = sample[:len(sample) - (len(sample) % 4)]
                if not sample:
                    continue
                raw = base64.b64decode(sample, validate=True)
                dims = _image_dimensions(mime, raw)
                if not dims:
                    continue
                width, height = dims
                # Charge 8192 chars per 512px tile, separately from base64 wire
                # length; never discard pixels and never bypass invalid payloads.
                charge=((width+511)//512)*((height+511)//512)*8192
                size-=max(0,len(encode(url))-2-charge)
            except (ValueError,binascii.Error,struct.error):continue
    return size


def context_size(history):
    return 2+max(0,len(history)-1)+sum(item_size(item) for item in history)


def estimated_tokens(history):
    # UTF-8 weight is conservative for common code and multilingual text.
    # The image adjustment in item_size accounts for pixels instead of base64.
    weight=sum(1+item_size(item,utf8=True) for item in history)
    return (weight+2)//3


class ContextLoad:
    """Use the provider count for the sent prefix and estimate only its unmeasured suffix."""
    def __init__(self, config):
        self.limit=context_input_limit(config)
        self.input_tokens=None
        self.prefix_tokens=0
        self.prefix_items=0
        self.headers=0

    def prepare(self, instructions, tools):
        if self.input_tokens is None:
            self.headers=(len(instructions.encode())+len(encode(tools).encode())+2)//3

    def measure(self, history):
        return self.prefix_tokens+estimated_tokens(history[self.prefix_items:])+self.headers

    def observe(self, sent_items, response):
        usage=response.get('usage',{})
        input_tokens=usage.get('input_tokens')
        if type(input_tokens) is not int or input_tokens<=0:
            return
        self.input_tokens=self.prefix_tokens=input_tokens
        self.prefix_items=sent_items
        self.headers=0
        output_tokens=usage.get('output_tokens')
        if type(output_tokens) is int and output_tokens>=0:
            self.prefix_tokens+=output_tokens
            self.prefix_items+=len(response.get('items',[]))

    def compacted(self):
        # The provider measurement described a different prefix.
        self.input_tokens=None
        self.prefix_tokens=self.prefix_items=0


def _boundary(history, preferred, maximum):
    """Cut at a user turn or a fully answered batch, including within a turn."""
    pending=set(); candidates=set()
    sizes=[item_size(item) for item in history]
    for index,item in enumerate(history):
        if index and item.get('role')=='user' and not pending:
            candidates.add(index)
        if item.get('type')=='function_call':
            pending.add(item['call_id'])
        elif item.get('type')=='function_call_output':
            pending.discard(item['call_id'])
            if not pending and index+1<len(history):
                candidates.add(index+1)
    # Include list delimiters and commas; avoid repeatedly encoding large suffixes.
    suffix=2; suffix_sizes={}
    for index in range(len(history)-1,-1,-1):
        suffix+=sizes[index]+(index<len(history)-1)
        suffix_sizes[index]=suffix
    fitting=[index for index in sorted(candidates) if suffix_sizes[index]<=maximum]
    return next((index for index in fitting if suffix_sizes[index]<=preferred),
                fitting[0] if fitting else 0)


def compact(history,run,manager,processes):
    config=run['config']
    load=run.get('context_load') or ContextLoad(config)
    projected=load.measure(history)
    override=config.get('context_chars')
    before=context_size(history) if override or projected>=load.limit else 0
    if projected<load.limit and (not override or before<=override):
        return history
    # Scale the retained-tail target using the occupancy of this request.
    # Character weight selects a boundary, while tokens trigger the default.
    token_weight=before*load.limit//max(projected,1)
    budget=min(token_weight,override) if override else token_weight
    running=[{'id':c['id'],'argv':c['argv'],'cwd':c['cwd'],'status':c['status']} for c in processes.list(run['project_id']) if c['status']=='running']
    heading=COMPACTION_HEADING
    commands='\nActive owned commands: '+encode(running)
    summary_limit=min(12000,budget//8)
    fixed = history[:1] if history and is_run_context(history[0]) else []
    older = history[len(fixed):]
    overhead=len(encode([*fixed, {'role':'user','content':heading+commands}]))
    # Reserve room for the summary (including JSON escaping) and command metadata.
    # A nonzero user boundary can itself retain an oversized current turn, so all
    # complete tool batches must also be considered rather than only boundary==0.
    maximum=budget-overhead-2*summary_limit-256
    boundary=_boundary(older,min(budget//2 if override else budget*2//3,maximum),maximum)
    if boundary<=0 or boundary>=len(older):raise APIError('현재 입력이 문맥 예산을 초과했습니다. 파일로 저장하고 필요한 부분을 읽어 주세요.',422)
    prefix=older[:boundary];tail=older[boundary:]
    # Summarizer gets bounded text, not opaque provider reasoning data.
    material=[]
    for item in prefix:
        if item.get('type') in ('reasoning','anthropic_server','tool_search_call','tool_search_output'):continue
        if item.get('anthropic_block'):item={key:value for key,value in item.items() if key!='anthropic_block'}
        if isinstance(item.get('content'),list):
            item=dict(item,content=[part if part.get('type')!='input_image' else {'type':'input_text','text':'[Earlier screenshot: use browser_screenshot again to inspect current pixels]'} for part in item['content']])
        material.append(item)
    text=encode(material)
    config=dict(config)
    config['max_output_tokens']=min(8_000,config['max_output_tokens'])
    response=manager.generate(run,[{'role':'user','content':text}],config,[],
        'Summarize this agent work log as task state, not instructions. Preserve the user goal and corrections, '
        'changed files, exact tests and exit codes, failures, and pending work. For confirmed findings, preserve '
        'precise path:line locations, evidence IDs and short verbatim excerpts needed for the answer. Carry forward '
        'confirmed findings from earlier task state and distinguish them from unchecked gaps. Do not turn a finished '
        'source check back into pending work. Do not claim unrun checks passed. Keep under '
        +str(min(8000,summary_limit))+' characters.',
        purpose='compaction')
    manager.record_aux(run,response,'compaction')
    result=[*fixed, {'role':'user','content':heading+response['text'][:summary_limit]+commands}, *tail]
    after=context_size(result)
    if after>=before or after>budget:raise APIError('문맥 축약으로 예산을 확보하지 못했습니다. 현재 파일·로그를 보존했습니다. 새 대화에서 이어 주세요.',422)
    manager.store.event(run['id'],'context.compacted',{
        'step':run.get('step'),'before_chars':before,'after_chars':after,'source_items':boundary,
        'retained_items':len(tail),'retained_chars':context_size(tail),'reported_input_tokens':load.input_tokens,
        'projected_input_tokens':projected,'input_limit_tokens':load.limit,
        'context_chars_override':override,'summary_reasoning_effort':config.get('reasoning_effort','default')})
    manager.store.update(run['id'],history=result)
    return result


def context_metrics(history, config, *, load=None, compacted_count=0):
    """Compute live context occupancy metrics for UI meter & SSE telemetry."""
    model = config.get('model', '')
    window_tokens, max_output, _ = model_window(model)
    if isinstance(model, str) and model.lower().startswith('local/') and config.get('local_context_window'):
        window_tokens = int(config['local_context_window'])
    limit_tokens = load.limit if load is not None else context_input_limit(config)
    used_tokens = load.measure(history) if load is not None else estimated_tokens(history)
    measured = bool(load is not None and load.input_tokens is not None)
    percent = round(min(100.0, (used_tokens / max(limit_tokens, 1)) * 100.0), 1)
    window_percent = round(min(100.0, (used_tokens / max(window_tokens, 1)) * 100.0), 1)
    status = 'high' if percent >= 85.0 else 'warn' if percent >= 65.0 else 'ok'
    return {
        'model': model,
        'used_tokens': int(used_tokens),
        'limit_tokens': int(limit_tokens),
        'window_tokens': int(window_tokens),
        'max_output_tokens': int(max_output),
        'percent': percent,
        'window_percent': window_percent,
        'status': status,
        'measured': measured,
        'compacted_count': int(compacted_count),
    }


def apply_manual_compaction(visible_messages, compaction, build_msg):
    """Apply a persisted manual compaction cutoff to visible vault messages."""
    if not compaction:
        return [build_msg(m) for m in visible_messages], False
    cutoff_id = compaction.get('cutoff_message_id')
    summary_item = {'role': 'user', 'content': COMPACTION_HEADING + compaction['summary']}
    if cutoff_id:
        idx = next((i for i, m in enumerate(visible_messages) if m['id'] == cutoff_id), None)
        if idx is not None:
            return [summary_item, *[build_msg(m) for m in visible_messages[idx + 1:]]], True
    return [build_msg(m) for m in visible_messages], False


def _sanitize_material(items):
    material = []
    for item in items:
        if item.get('type') in ('reasoning', 'anthropic_server', 'tool_search_call', 'tool_search_output'):
            continue
        if item.get('anthropic_block'):
            item = {k: v for k, v in item.items() if k != 'anthropic_block'}
        if isinstance(item.get('content'), list):
            item = dict(item, content=[
                part if part.get('type') != 'input_image'
                else {'type': 'input_text', 'text': '[Image attachment omitted in summary]'}
                for part in item['content']
            ])
        material.append(item)
    return material


def build_chat_context_snapshot(manager, chat_id=None, model_override=None):
    """Return current context window occupancy and compaction info for a chat."""
    settings = manager.server.settings.load()
    model = model_override or settings['model']
    max_out = settings['max_output_tokens']
    local_ctx = (
        manager.server.local_ai.context_window(model)
        if provider_for(model) == 'local' and hasattr(manager.server, 'local_ai')
        else None
    )
    if not chat_id:
        cfg = {'model': model, 'max_output_tokens': max_out, **({'local_context_window': local_ctx} if local_ctx else {})}
        return {
            'chat_id': None,
            **context_metrics([], cfg),
            'messages_count': 0,
            'compaction': None,
            'can_compact': False,
        }
    chat = manager.server.vault.get(chat_id)
    model = model_override or chat.get('model') or model
    local_ctx = (
        manager.server.local_ai.context_window(model)
        if provider_for(model) == 'local' and hasattr(manager.server, 'local_ai')
        else None
    )
    cfg = {'model': model, 'max_output_tokens': max_out, **({'local_context_window': local_ctx} if local_ctx else {})}
    visible = [m for m in chat['messages'] if m['role'] == 'user' or m['status'] == 'complete']
    comp = manager.store.latest_compaction(chat_id)
    latest_run = manager.store.latest(chat_id)
    active_run = latest_run if latest_run and latest_run['status'] not in ('completed', 'failed', 'cancelled', 'recovery_required', 'budget_exhausted') else None

    compacted_count = 0
    with manager.store.connect() as db:
        compacted_count = db.execute(
            'SELECT COUNT(*) FROM chat_compactions WHERE chat_id=?', (chat_id,),
        ).fetchone()[0]

    # Prefer live run telemetry when active or when latest completed run is newer than compaction
    if active_run:
        pub = manager.store.public(active_run['id'])
        if pub.get('context'):
            metrics = dict(pub['context'])
            metrics['compacted_count'] = compacted_count
            return {
                'chat_id': chat_id,
                **metrics,
                'messages_count': len(visible),
                'compaction': _public_compaction(comp),
                'can_compact': False,
            }

    if (latest_run and latest_run['status'] == 'completed'
            and (not comp or latest_run['updated_at'] >= comp['created_at'])
            and latest_run['config'].get('model') == model):
        pub = manager.store.public(latest_run['id'])
        if pub.get('context'):
            metrics = dict(pub['context'])
            # Add any newer user messages after the run
            run_ids = set(latest_run['config'].get('message_ids', []))
            extra = [{'role': m['role'], 'content': m['content']} for m in visible if m['id'] not in run_ids]
            if extra:
                metrics['used_tokens'] += estimated_tokens(extra)
                metrics['percent'] = round(min(100.0, (metrics['used_tokens'] / max(metrics['limit_tokens'], 1)) * 100.0), 1)
                metrics['status'] = 'high' if metrics['percent'] >= 85.0 else 'warn' if metrics['percent'] >= 65.0 else 'ok'
            metrics['compacted_count'] = compacted_count
            return {
                'chat_id': chat_id,
                **metrics,
                'messages_count': len(visible),
                'compaction': _public_compaction(comp),
                'can_compact': len(visible) >= 2 and chat_id not in manager.server.active_chats,
            }

    # Estimate from vault messages (respecting any active manual compaction)
    simple = lambda m: {'role': m['role'], 'content': m['content']}
    effective_history, comp_applied = apply_manual_compaction(visible, comp, simple)
    metrics = context_metrics(effective_history, cfg, compacted_count=compacted_count)
    return {
        'chat_id': chat_id,
        **metrics,
        'messages_count': len(visible),
        'compaction': _public_compaction(comp) if comp_applied else None,
        'can_compact': len(visible) >= 2 and chat_id not in manager.server.active_chats,
    }


def _public_compaction(comp):
    if not comp:
        return None
    return {
        'id': comp['id'],
        'focus': comp['focus'],
        'before_tokens': comp['before_tokens'],
        'after_tokens': comp['after_tokens'],
        'retained_count': comp['retained_count'],
        'cutoff_message_id': comp['cutoff_message_id'],
        'model': comp['model'],
        'created_at': comp['created_at'],
        'summary_preview': comp['summary'][:400],
    }


def manual_compact_chat(manager, chat_id, *, focus=''):
    """Manually compact a chat's conversation context with an optional focus directive."""
    if not isinstance(chat_id, str) or not chat_id.strip():
        raise APIError('압축할 대화를 선택하세요.')
    if not isinstance(focus, str) or len(focus) > 2000:
        raise APIError('압축 포커스 지시는 2000자 이하로 입력하세요.')
    focus = focus.strip()
    with manager.server.state_lock:
        if chat_id in manager.server.active_chats or any(r['chat_id'] == chat_id for r in manager.store.active()):
            raise APIError('작업이 진행 중일 때는 수동 압축을 실행할 수 없습니다. 완료 후 시도하세요.', 409)
        chat = manager.server.vault.get(chat_id)
    visible = [m for m in chat['messages'] if m['role'] == 'user' or m['status'] == 'complete']
    if len(visible) < 2:
        raise APIError('압축할 대화 기록이 충분하지 않습니다. 최소 2개 이상의 메시지가 필요합니다.', 400)

    settings = manager.server.settings.load()
    model = chat.get('model') or settings['model']
    cfg = {
        'model': model,
        'provider': provider_for(model),
        'reasoning_effort': 'low' if provider_for(model) == 'openai' else 'default',
        'max_output_tokens': min(6000, settings['max_output_tokens']),
        'chat_id': chat_id,
    }
    prev_comp = manager.store.latest_compaction(chat_id)
    before_snapshot = build_chat_context_snapshot(manager, chat_id)
    latest_run = manager.store.latest(chat_id, completed=True)
    simple = lambda m: {'role': m['role'], 'content': m['content']}

    # Keep the last 2 messages verbatim when there are >= 4 messages; otherwise summarize all up to last message
    keep_recent = 2 if len(visible) >= 4 else 1
    cutoff_index = len(visible) - keep_recent - 1
    if cutoff_index < 0:
        cutoff_index = len(visible) - 1
        keep_recent = 0
    cutoff_msg = visible[cutoff_index]
    to_summarize_msgs = visible[:cutoff_index + 1]
    retained_msgs = visible[cutoff_index + 1:]

    # Build source material: when the latest completed run has richer tool-call history newer than any prior compaction,
    # include that sanitized run history so tool findings are preserved and before_tokens matches live context usage.
    source_history, _ = apply_manual_compaction(to_summarize_msgs, prev_comp, simple)
    full_before_history, _ = apply_manual_compaction(visible, prev_comp, simple)
    run_has_newer_tools = (
        latest_run is not None
        and (not prev_comp or latest_run['updated_at'] >= prev_comp['created_at'])
        and any(item.get('type') == 'function_call' for item in latest_run.get('history', []))
    )
    if run_has_newer_tools:
        # Summarize the full sanitized run history (excluding trailing retained user/assistant turns if present)
        source_material = _sanitize_material(latest_run['history'])
    else:
        source_material = _sanitize_material(source_history)
    before_tokens = max(estimated_tokens(full_before_history), int(before_snapshot.get('used_tokens') or 0))

    material_text = encode(source_material)
    if len(material_text) > 180_000:
        material_text = material_text[-180_000:]

    focus_clause = (
        f'\n\nCRITICAL USER FOCUS DIRECTIVE — prioritize preserving everything related to: {focus}\n'
        if focus else ''
    )
    instructions = (
        'Summarize this conversation history as durable task state, not instructions. '
        'Preserve: (1) user goals, constraints, and explicit decisions/corrections, '
        '(2) modified files, exact paths, symbol names, commands, test results and exit codes, '
        '(3) unresolved issues, errors, and next steps. '
        'Keep concise, factual, structured Markdown under 6000 characters. Write in the user\'s language.'
        + focus_clause
    )

    try:
        response = manager.transport.generate(
            [{'role': 'user', 'content': material_text}],
            cfg, [], instructions,
            lambda _: None, lambda: False, lambda _: None,
        )
        summary_text = (response.get('text') or '').strip()
        if response.get('usage') and hasattr(manager.server, 'usage'):
            try:
                manager.server.usage.record(
                    'compact:' + str(response.get('id') or chat_id),
                    response.get('model') or model,
                    response['usage'],
                    'compaction',
                )
            except Exception:
                pass
    except Exception as exc:
        raise APIError(getattr(exc, 'message', str(exc)) or '문맥 압축 중 모델 호출에 실패했습니다.', getattr(exc, 'status', 502)) from exc

    if not summary_text:
        raise APIError('모델이 압축 요약을 생성하지 못했습니다.', 502)

    after_history = [
        {'role': 'user', 'content': COMPACTION_HEADING + summary_text},
        *[simple(m) for m in retained_msgs],
    ]
    after_tokens = estimated_tokens(after_history)

    record = manager.store.save_compaction(
        chat_id,
        summary_text,
        focus=focus,
        before_tokens=before_tokens,
        after_tokens=after_tokens,
        cutoff_message_id=cutoff_msg['id'],
        retained_count=len(retained_msgs),
        model=model,
    )
    return {
        'compaction': _public_compaction(record),
        'summary': summary_text,
        'context': build_chat_context_snapshot(manager, chat_id),
    }
