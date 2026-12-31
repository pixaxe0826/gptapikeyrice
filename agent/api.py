"""HTTP routes for the native runner, before legacy chat routes."""
import json
import time
import threading
import sys
from runtime_paths import shell_prefix,coding_python
from urllib.parse import parse_qs

from provider import APIError
from .store import TERMINAL


def get(handler, path, query):
    manager=handler.server.agent
    if path == '/api/chats/context':
        from .context import build_chat_context_snapshot
        handler.json(build_chat_context_snapshot(
            manager,
            query.get('chat_id', [None])[0],
            model_override=query.get('model', [None])[0],
        ))
        return True
    if path == '/api/checkpoints':
        handler.json({'checkpoints': manager.router.checkpoints.listing(query.get('chat_id', [''])[0])})
        return True
    if path=='/api/runtime':
        handler.json({'app':'openai-local-chat-v1','agent_version':1,'active_runs':len(manager.store.active()),
                      'platform':sys.platform,'shell_prefix':shell_prefix(),'python':coding_python(),
                      'instance_id':handler.server.instance_id,'desktop_launcher':handler.server.desktop_launcher,
                      'login_required':handler.server.auth.required,
                      'min_password_length':handler.server.auth.min_password_length,
                      'process_job_bound':getattr(handler.server,'process_job_bound',False),
                      'active_legacy':len(handler.server.active_chats-set(r['chat_id'] for r in manager.store.active())),
                      'active_verifications':manager.router.verification.active() if hasattr(manager.router,'verification') else 0,
                      'active_memory_jobs':manager.router.organizer.active() if hasattr(manager.router,'organizer') else 0,
                      'active_history_searches':handler.server.vault.semantic.status()['active'] if handler.server.vault.semantic else 0,
                      'features':['runs','replay','cancellation','progress_reports','auto_continuation','persistent']+getattr(manager.router,'capabilities',[])})
        return True
    if path=='/api/persistent/settings':
        handler.json({'settings':manager.persistent.settings()})
        return True
    if path=='/api/linked-folder':
        pid = query.get('project_id', [None])[0]
        handler.json({'folder':manager.router.linked_folder.status(pid)})
        return True
    if path.startswith('/api/attachments/'):
        parts=path.split('/')
        if len(parts)==4:
            meta, data = manager.router.attachments.read_bytes(parts[3])
            handler.send_response(200)
            handler.send_header('Content-Type', meta['mime'])
            disposition = 'inline' if meta['kind'] == 'image' else 'attachment'
            from urllib.parse import quote
            safe_ascii = ''.join(ch if 32 <= ord(ch) < 127 and ch not in '"\\' else '_' for ch in meta['name']) or 'file'
            handler.send_header('Content-Disposition', f'{disposition}; filename="{safe_ascii}"; filename*=UTF-8\'\'{quote(meta["name"])}')
            handler.send_header('Content-Length', str(len(data)))
            handler.end_headers()
            if handler.command != 'HEAD':
                handler.wfile.write(data)
            return True
        if len(parts)==5 and parts[4]=='preview':
            handler.json(manager.router.attachments.preview(parts[3]))
            return True
    if path=='/api/linked-folder/stream':
        session_id=query.get('session_id',[''])[0]
        if not session_id:
            raise APIError('브라우저 세션 ID가 필요합니다.')
        handler.send_response(200)
        handler.send_header('Content-Type','text/event-stream; charset=utf-8')
        handler.send_header('Cache-Control','no-cache')
        handler.send_header('Connection','close')
        handler.end_headers(); handler.close_connection=True
        deadline=time.monotonic()+22
        try:
            while time.monotonic()<deadline:
                items, alive = manager.router.linked_folder.poll_requests(session_id, 0.25)
                if not alive:
                    handler.wfile.write(b'event: closed\ndata: {}\n\n')
                    handler.wfile.flush()
                    break
                if items:
                    for item in items:
                        data=json.dumps(item,ensure_ascii=False)
                        handler.wfile.write(('event: request\ndata: '+data+'\n\n').encode('utf-8'))
                    handler.wfile.flush()
                else:
                    handler.wfile.write(b': heartbeat\n\n')
                    handler.wfile.flush()
        except (BrokenPipeError,ConnectionResetError,OSError):
            pass
        return True
    if path=='/api/runs':
        chat_id=query.get('chat_id',[None])[0]
        if chat_id:
            run=manager.store.latest(chat_id)
            handler.json({'run':manager.store.public(run['id']) if run else None})
        else:
            handler.json({'runs':[manager.store.public(r['id']) for r in manager.store.active() if not r['parent_run_id']]})
        return True
    if path.startswith('/api/runs/'):
        parts=path.split('/')
        run_id=parts[3]
        run=manager.store.get(run_id)
        if len(parts)==5 and parts[4]=='live':
            handler.json(manager.live_snapshot(run_id))
            return True
        if len(parts)==5 and parts[4]=='persistent' and not run['parent_run_id']:
            handler.json({
                'run':manager.store.public(run_id),
                'persistent':manager.persistent_status(run_id),
                'tasks':[manager.workers.public(child) for child in manager.workers.children(run_id)],
            })
            return True
        if len(parts)==5 and parts[4]=='tasks' and not run['parent_run_id']:
            handler.json({'tasks':[manager.workers.public(child) for child in manager.workers.children(run_id)]})
            return True
        if len(parts)==6 and parts[4]=='tasks' and not run['parent_run_id']:
            child=next((item for item in manager.workers.children(run_id) if item['id']==parts[5]),None)
            if child is None:
                raise APIError('이 작업의 하위 에이전트를 찾을 수 없습니다.',404)
            visible={'assistant.commentary','tool.start','tool.result','approval.denied'}
            transcript=[event for event in manager.store.events(child['id'],limit=1000) if event['type'] in visible][-80:]
            from .evidence import clean
            handler.json({'task':manager.workers.public(child),'contract':child['contract'],
                          'transcript':clean(transcript),'evidence':manager.router.evidence.listing(child,limit=40)})
            return True
        if run['parent_run_id'] and len(parts)==5 and parts[4] in ('result','checkpoint'):
            raise APIError('하위 작업 결과는 상위 작업에 연결됩니다.',403)
        if len(parts) == 5 and parts[4] == 'checkpoint':
            handler.json(manager.router.checkpoints.preview(run_id))
            return True
        if len(parts)==5 and parts[4]=='result':
            if not handler.server.auth.authenticated(handler.headers.get('Cookie')):
                raise APIError('로그인이 필요합니다.',401)
            handler.json(manager.result(run_id));return True
        if len(parts)==4:
            handler.json({'run':manager.store.public(run_id)}); return True
        if len(parts)==5 and parts[4]=='events':
            try:
                after=max(int(query.get('after',['0'])[0]),int(handler.headers.get('Last-Event-ID','0')))
                if after<0: raise ValueError()
            except ValueError: raise APIError('사건 순서를 확인하세요.') from None
            handler.send_response(200)
            handler.send_header('Content-Type','text/event-stream; charset=utf-8')
            handler.send_header('Connection','close')
            handler.end_headers(); handler.close_connection=True
            deadline=time.monotonic()+22
            try:
                while time.monotonic()<deadline:
                    events=manager.store.events(run_id,after)
                    for event in events:
                        after=event['seq']
                        data=json.dumps(event,ensure_ascii=False)
                        handler.wfile.write(('id: '+str(after)+'\ndata: '+data+'\n\n').encode('utf-8'))
                    handler.wfile.flush()
                    run=manager.store.get(run_id)
                    if run['status'] in TERMINAL and not events:
                        break
                    if not events:
                        handler.wfile.write(b': heartbeat\n\n'); handler.wfile.flush()
                        time.sleep(.2)
            except (BrokenPipeError,ConnectionResetError,OSError): pass
            return True
    return manager.router.http_get(handler,path,query) if hasattr(manager.router,'http_get') else False


def post(handler, path, body):
    manager=handler.server.agent
    parts = path.split('/')
    if path == '/api/chats/compact':
        from .context import manual_compact_chat
        handler.json(manual_compact_chat(manager, body.get('chat_id'), focus=body.get('focus', '')))
        return True
    if len(parts) == 5 and parts[1:3] == ['api', 'runs'] and parts[4] == 'checkpoint':
        handler.json(manager.router.checkpoints.restore(parts[3], body.get('preview_token')))
        return True
    if path=='/api/runtime/shutdown':
        checking=manager.router.verification.active() if hasattr(manager.router,'verification') else 0
        checking+=manager.router.organizer.active() if hasattr(manager.router,'organizer') else 0
        checking+=handler.server.vault.semantic.status()['active'] if handler.server.vault.semantic else 0
        if hasattr(manager.router,'processes'):
            with manager.store.connect() as db:checking+=db.execute("SELECT COUNT(*) FROM processes WHERE status IN ('running','prepared','starting')").fetchone()[0]
        if not body.get('cancel') and (manager.store.active() or handler.server.active_chats or checking):raise APIError('진행 중인 작업이 있습니다.',409)
        handler.json({'ok':True})
        threading.Thread(target=handler.server.shutdown,daemon=True).start();return True
    if path=='/api/persistent/settings':
        handler.json({'settings':manager.persistent.configure(body)})
        return True
    if path=='/api/linked-folder/connect':
        handler.json({'folder':manager.router.linked_folder.connect(body)})
        return True
    if path=='/api/linked-folder/disconnect':
        handler.json({'folder':manager.router.linked_folder.disconnect(body)})
        return True
    if path=='/api/linked-folder/respond':
        handler.json(manager.router.linked_folder.respond(body))
        return True
    if path=='/api/linked-folder/browse':
        handler.json(manager.router.linked_folder.browse(body))
        return True
    if path=='/api/attachments':
        handler.json({'attachment':manager.router.attachments.save(body)})
        return True
    if len(parts) == 5 and parts[1:3] == ['api', 'attachments'] and parts[4] == 'delete':
        handler.json(manager.router.attachments.delete(parts[3]))
        return True
    if len(parts) == 5 and parts[1:3] == ['api', 'runs'] and parts[4] == 'steer':
        handler.json(manager.steer_run(parts[3], body))
        return True
    if len(parts) == 6 and parts[1:3] == ['api', 'runs'] and parts[4] == 'steer':
        if parts[5] == 'cancel':
            handler.json(manager.cancel_run_steer(parts[3], body)); return True
        if parts[5] == 'interrupt':
            handler.json(manager.escalate_run_steer(parts[3], body)); return True
    if len(parts) == 6 and parts[1:3] == ['api', 'runs'] and parts[4] == 'persistent':
        action = parts[5]
        if action == 'steer':
            handler.json({'persistent':manager.steer_persistent(parts[3], body)}); return True
        if action == 'pause':
            handler.json({'persistent':manager.pause_persistent(parts[3], body)}); return True
        if action == 'resume':
            handler.json({'persistent':manager.resume_persistent(parts[3])}); return True
    if len(parts) == 7 and parts[1:3] == ['api', 'runs'] and parts[4:6] == ['persistent', 'steer']:
        if parts[6] == 'cancel':
            handler.json({'persistent':manager.cancel_persistent_steer(parts[3], body)}); return True
        if parts[6] == 'interrupt':
            handler.json({'persistent':manager.escalate_persistent_steer(parts[3], body)}); return True
    if path=='/api/runs/headless':
        if not handler.server.auth.authenticated(handler.headers.get('Cookie')):
            raise APIError('로그인이 필요합니다.',401)
        handler.json({'run':manager.create_headless(body)},202);return True
    if path=='/api/runs':
        handler.json({'run':manager.create(body)}); return True
    if path.startswith('/api/runs/') and path.endswith('/cancel'):
        parts=path.split('/')
        if len(parts)==5:
            handler.json({'run':manager.cancel(parts[3])}); return True
    if path.startswith('/api/runs/') and path.endswith('/resume'):
        parts=path.split('/')
        if len(parts)==5:handler.json({'run':manager.resume(parts[3],body)});return True
    return manager.router.http_post(handler,path,body) if hasattr(manager.router,'http_post') else False
