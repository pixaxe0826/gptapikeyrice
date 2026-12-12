"""ACP v1 over newline-delimited JSON-RPC on local standard I/O."""
import argparse
from dataclasses import dataclass, field
import json
from pathlib import Path
from queue import Empty, Queue
import sys
import threading
import time
from uuid import uuid4

from knowledge import VaultError
from provider import APIError
from runtime_paths import default_data_dir
from .context import estimated_tokens
from .model_context import context_input_limit
from .evidence import clean
from .files import redact
from .store import TERMINAL
from .transport import Cancelled


MAX_FRAME = 4_000_000


@dataclass
class Session:
    project: str
    lock: threading.Lock = field(default_factory=threading.Lock)
    cancel: threading.Event = field(default_factory=threading.Event)
    run_id: str | None = None


class RPCError(Exception):
    def __init__(self, code, message):
        super().__init__(message)
        self.code = code


class ACP:
    def __init__(self, server, source, target):
        self.server = server
        self.manager = server.agent
        self.source = source
        self.target = target
        self.sessions = {}
        self.capabilities = None
        self.closed = threading.Event()
        self.output_lock = threading.Lock()
        self.pending_lock = threading.Lock()
        self.pending = {}
        self.workers = set()

    def send(self, **message):
        data = (json.dumps(dict(jsonrpc='2.0', **message), ensure_ascii=False) + '\n').encode()
        with self.output_lock:
            self.target.write(data)
            self.target.flush()

    def notify(self, session_id, kind, **fields):
        self.send(method='session/update', params={
            'sessionId':session_id, 'update':dict(sessionUpdate=kind, **fields),
        })

    def text(self, session_id, text):
        if text:
            self.notify(session_id, 'agent_message_chunk', content={'type':'text', 'text':text})

    def client(self, method, session_id, params, cancelled, timeout=60):
        request_id = 'agent:' + uuid4().hex
        slot = Queue(maxsize=1)
        with self.pending_lock:
            self.pending[request_id] = slot
        try:
            self.send(id=request_id, method=method, params=dict(params, sessionId=session_id))
            deadline = time.monotonic() + timeout
            while not self.closed.is_set() and not cancelled():
                if time.monotonic() >= deadline:
                    raise TimeoutError(method)
                try:
                    response = slot.get(timeout=.2)
                except Empty:
                    continue
                if 'result' not in response or not isinstance(response['result'], dict):
                    raise APIError('편집기 작업을 완료하지 못했습니다.', 502)
                return response['result']
            raise Cancelled()
        finally:
            with self.pending_lock:
                self.pending.pop(request_id, None)

    def read_editor(self, run, args, cancelled):
        fs = self.capabilities.get('fs') or {}
        if fs.get('readTextFile') is not True:
            return None
        path = self.manager.router.files.path(run['project_id'], args['path'])
        result = self.client('fs/read_text_file', run['config']['client_session'],
                             {'path':str(path),'line':args['offset'],'limit':args['limit']}, cancelled)
        value = result.get('content')
        if not isinstance(value, str):
            raise APIError('편집기 파일 내용을 읽지 못했습니다.', 502)
        return redact(value[:160000])

    def foreground_command(self, run, args, cancelled):
        if self.capabilities.get('terminal') is not True:
            return None
        project = self.manager.router.projects.get(run['project_id'])
        if not project['config']['commands']:
            raise APIError('이 프로젝트의 명령 실행이 꺼져 있습니다.', 403)
        argv = args['argv']
        timeout = args['timeout_seconds']
        if not argv or len(argv)>200 or type(timeout) is not int or not 0<=timeout<=7200:
            raise APIError('명령 인자 또는 시간 한도를 확인하세요.')
        if any(not isinstance(arg,str) or '\0' in arg or len(arg)>100000 for arg in argv):
            raise APIError('실행할 명령 인자를 확인하세요.')
        cwd = self.manager.router.files.path(project['id'], args['cwd'], directory=True)
        if not cwd.is_dir():
            raise APIError('작업 폴더가 없습니다.',404)
        session = run['config']['client_session']
        terminal = self.client('terminal/create',session,{'command':argv[0],'args':argv[1:],
            'cwd':str(cwd),'outputByteLimit':64000},cancelled).get('terminalId')
        if not isinstance(terminal,str):
            raise APIError('편집기 터미널 ID가 없습니다.', 502)
        params = {'terminalId':terminal}
        try:
            result = self.client('terminal/wait_for_exit',session,params,cancelled,timeout or 120)
            output = self.client('terminal/output',session,params,cancelled)
            code = result.get('exitCode')
            return {'status':'completed' if code == 0 else 'failed','exit_code':code,
                    'stdout':redact(str(output.get('output',''))[:64000]), 'stderr':'',
                    'truncated':bool(output.get('truncated')), 'finished':True}
        finally:
            if not self.closed.is_set():
                try:
                    # Releasing also terminates a still-running client process.
                    self.client('terminal/release',session,params,lambda:False,5)
                except (APIError, TimeoutError, Cancelled, OSError):
                    pass

    def permission(self, session_id, run_id, event, call_id, cancelled):
        options = [
            {'optionId':'allow-once','name':'Allow once','kind':'allow_once'},
            {'optionId':'reject-once','name':'Reject','kind':'reject_once'},
        ]
        approved = False
        try:
            answer = self.client('session/request_permission',session_id,
                {'options':options,'toolCall':{'toolCallId':call_id or event['id'],
                    'title':event['tool'],'rawInput':event['arguments']}},cancelled,3600)
            outcome = answer.get('outcome')
            approved = isinstance(outcome,dict) and outcome.get('outcome')=='selected' and outcome.get('optionId')=='allow-once'
        except (APIError, TimeoutError, Cancelled):
            pass
        with self.manager.store.connect() as db:
            db.execute("UPDATE approvals SET status=? WHERE id=? AND run_id=? AND status='pending'",
                       ('approved' if approved and not cancelled() else 'denied',event['id'],run_id))
        if approved and not cancelled() and call_id:
            self.notify(session_id,'tool_call_update',toolCallId=call_id,status='in_progress')

    def new(self, params):
        cwd = params.get('cwd')
        if not isinstance(cwd,str) or not Path(cwd).is_absolute():
            raise RPCError(-32602, 'An absolute project directory is required.')
        if params.get('mcpServers'):
            raise RPCError(-32602, 'Configure MCP servers in GPT Local.')
        root = Path(cwd).resolve()
        if not root.is_dir():
            raise RPCError(-32602, 'The project directory does not exist.')
        projects = self.manager.router.projects
        with self.server.state_lock:
            project = next((row for row in projects.all() if Path(row['root'])==root),None)
            if project is None:
                project = projects.create(root.name or 'Editor project', str(root))
            session_id = str(uuid4())
            settings = self.server.settings.load()
            self.server.vault.save({'id':session_id,'title':project['name'],'shared':False,
                                    'model':settings['model'],'reasoning_effort':settings['reasoning_effort'],
                                    'messages':[]})
            projects.for_chat(project['id'], session_id)
            self.sessions[session_id] = Session(project['id'])
        return {'sessionId':session_id}

    def stream_turn(self, session_id, run_id, cancelled):
        seq, current_call, round_text = 0, None, ''
        while True:
            for item in self.manager.store.events(run_id,seq,limit=200):
                seq = item['seq']
                kind, value = item['type'], item['data']
                if kind == 'round.start':
                    round_text = ''
                elif kind == 'text.delta':
                    round_text += value['text']
                    self.text(session_id,value['text'])
                elif kind == 'tool.start':
                    current_call = value['call_id']
                    self.notify(session_id,'tool_call',toolCallId=current_call,title=value['name'],
                                status='pending',rawInput=value['arguments'])
                elif kind == 'tool.result':
                    self.notify(session_id,'tool_call_update',toolCallId=value['call_id'],
                                status='completed' if value['status']=='succeeded' else 'failed',
                                rawOutput=clean(value['result']))
                elif kind == 'approval.requested':
                    self.permission(session_id,run_id,value,current_call,cancelled)
                elif kind == 'plan.updated':
                    entries = [{'content':step['title'],'priority':'medium',
                                'status':step['status']} for step in value['steps']]
                    self.notify(session_id,'plan',entries=entries)
            state = self.manager.store.get(run_id)
            if state['status'] in TERMINAL:
                # Drain terminal events appended while traversing the current page.
                if self.manager.store.events(run_id,seq,limit=1):
                    continue
                break
            if self.closed.is_set():
                self.manager.cancel(run_id)
            time.sleep(.075)

        halted = state['status']
        if halted == 'completed':
            answer = state['content']
            self.text(session_id,answer[len(round_text):] if answer.startswith(round_text) else answer)
        usage = self.manager.store.public(run_id)['usage']
        if usage['total_tokens']:
            config = state['config']
            used = estimated_tokens(state['history'])
            size = context_input_limit(config)
            if override := config.get('context_chars'):
                size = min(size, override//4)
            size = max(used, size)
            self.notify(session_id,'usage_update',used=used,size=size,
                        _meta={'gpt-local':{'tokens':usage,'estimatedContext':True}})
        if halted in ('failed','recovery_required'):
            raise RPCError(-32603, state['note'] or 'GPT Local could not finish the turn.')
        return {'stopReason':{'completed':'end_turn','cancelled':'cancelled',
                              'budget_exhausted':'max_turn_requests'}[halted]}

    def prompt(self, request_id, session_id, session, prompt):
        current_thread = threading.current_thread()
        try:
            if session.cancel.is_set() or self.closed.is_set():
                self.send(id=request_id,result={'stopReason':'cancelled'})
                return
            run = self.manager.create_headless({'project':session.project,'prompt':prompt,'unattended':False},
                                               client_session=session_id)
            session.run_id = run['id']
            if session.cancel.is_set():
                self.manager.cancel(session.run_id)
            result = self.stream_turn(session_id,run['id'],session.cancel.is_set)
            self.send(id=request_id,result=result)
        except (APIError, VaultError, RPCError) as exc:
            self.send(id=request_id,error={'code':getattr(exc,'code',-32603),'message':getattr(exc,'message',str(exc))})
        except BrokenPipeError:
            self.closed.set()
        except Exception:
            self.send(id=request_id,error={'code':-32603,'message':'GPT Local could not complete the editor request.'})
        finally:
            session.run_id = None
            session.lock.release()
            with self.pending_lock:
                self.workers.discard(current_thread)

    def receive(self, message):
        if not isinstance(message,dict) or message.get('jsonrpc')!='2.0':
            raise RPCError(-32600,'Invalid JSON-RPC request.')
        request_id = message.get('id')
        method = message.get('method')
        if method is None and ('result' in message or 'error' in message):
            if not isinstance(request_id, str):
                return None
            with self.pending_lock:
                slot = self.pending.pop(request_id,None)
            if slot:
                slot.put_nowait(message)
            return None
        params = message.get('params',{})
        if not isinstance(method,str) or not isinstance(params,dict):
            raise RPCError(-32602,'Invalid method or parameters.')
        if method=='initialize':
            if type(params.get('protocolVersion')) is not int:
                raise RPCError(-32602,'A protocol version is required.')
            capabilities = params.get('clientCapabilities') or {}
            if not isinstance(capabilities,dict) or ('fs' in capabilities and not isinstance(capabilities['fs'],dict)):
                raise RPCError(-32602,'Invalid client capabilities.')
            self.capabilities = capabilities
            return {'protocolVersion':1,'agentCapabilities':{'loadSession':False},'authMethods':[]}
        if self.capabilities is None:
            raise RPCError(-32600,'Initialize the ACP connection first.')
        if method=='authenticate':
            if params.get('methodId') not in (None,'local'):
                raise RPCError(-32602,'Use local GPT Local authentication.')
            return {}
        if method=='session/new':
            return self.new(params)
        if method not in ('session/prompt','session/cancel'):
            raise RPCError(-32601,'Method not found.')
        session_id = params.get('sessionId')
        session = self.sessions.get(session_id) if isinstance(session_id,str) else None
        if session is None:
            raise RPCError(-32602,'Unknown editor session.')
        if method=='session/cancel':
            session.cancel.set()
            active = session.run_id
            if active:
                self.manager.cancel(active)
            return {}
        blocks = params.get('prompt')
        if not isinstance(blocks,list) or any(not isinstance(block,dict) or block.get('type')!='text'
              or not isinstance(block.get('text'),str) for block in blocks):
            raise RPCError(-32602,'This ACP agent accepts text prompts.')
        prompt = '\n'.join(block['text'] for block in blocks)
        if not prompt.strip() or len(prompt)>200000 or request_id is None:
            raise RPCError(-32602,'A prompt request needs 1–200,000 characters and an ID.')
        if not session.lock.acquire(blocking=False):
            raise RPCError(-32602,'A prompt is already running in this session.')
        session.cancel.clear()
        worker = threading.Thread(target=self.prompt,args=(request_id,session_id,session,prompt),daemon=True)
        with self.pending_lock:
            self.workers.add(worker)
        worker.start()
        return None

    def serve(self):
        try:
            while line := self.source.readline(MAX_FRAME+1):
                if len(line)>MAX_FRAME:
                    self.send(id=None,error={'code':-32600,'message':'ACP frame exceeds 4 MB.'})
                    break
                try:
                    message = json.loads(line)
                except (ValueError, UnicodeError):
                    self.send(id=None,error={'code':-32700,'message':'Invalid JSON.'})
                    continue
                request_id = message.get('id') if isinstance(message,dict) else None
                try:
                    result = self.receive(message)
                    if request_id is not None and result is not None:
                        self.send(id=request_id,result=result)
                except (APIError,VaultError,RPCError) as exc:
                    if request_id is not None or not isinstance(message,dict):
                        self.send(id=request_id,error={'code':getattr(exc,'code',-32603),
                                                      'message':getattr(exc,'message',str(exc))})
        except BrokenPipeError:
            pass
        finally:
            self.closed.set()
            for session in self.sessions.values():
                session.cancel.set()
                active = session.run_id
                if active:
                    self.manager.cancel(active)
            with self.pending_lock:
                workers = tuple(self.workers)
            for worker in workers:
                worker.join(2)


def main(argv, factory):
    parser = argparse.ArgumentParser(prog='GPT Local acp')
    parser.add_argument('--data-dir',type=Path,default=default_data_dir())
    args = parser.parse_args(argv)
    try:
        server = factory(0,args.data_dir.expanduser().resolve())
    except (APIError,OSError) as exc:
        print(getattr(exc,'message',str(exc)),file=sys.stderr)
        return 1
    try:
        server.acp = ACP(server,sys.stdin.buffer,sys.stdout.buffer)
        server.acp.serve()
    finally:
        server.server_close()
    return 0
