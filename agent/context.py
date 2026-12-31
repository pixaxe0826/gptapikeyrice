"""Compact complete round groups while keeping pending tool pairs intact."""
import base64
import binascii
import struct
from provider import APIError
from .model_context import context_input_limit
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
