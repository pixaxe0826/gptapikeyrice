"""Windowless packaged launcher, also used by source Linux hosting."""
import argparse
import getpass
import json
import os
from pathlib import Path
import signal
import sys
import threading
import time
from urllib import request,error
import webbrowser
from runtime_paths import default_data_dir,frozen

def probe(state):
    try:
        with request.build_opener(request.ProxyHandler({})).open(state['origin']+'/health',timeout=2) as r:value=json.load(r)
        return value.get('instance_id')==state.get('instance_id') and value.get('app')=='openai-local-chat-v1'
    except (OSError,ValueError,KeyError):return False
def main(argv=None):
    argv=sys.argv[1:] if argv is None else argv
    if argv[:1]==['run']:
        from agent.headless import main as run_headless
        from app import create_server
        return run_headless(argv[1:],create_server)
    parser=argparse.ArgumentParser(description='GPT Local')
    parser.add_argument('--data-dir',type=Path,default=default_data_dir());parser.add_argument('--port',type=int)
    parser.add_argument('--host',default='127.0.0.1');parser.add_argument('--public-origin')
    parser.add_argument('--preview-origin');parser.add_argument('--preview-port',type=int,default=3001)
    parser.add_argument('--no-browser',action='store_true');parser.add_argument('--stop',action='store_true')
    parser.add_argument('--set-password',action='store_true')
    parser.add_argument('--smoke-test',action='store_true');parser.add_argument('--result',type=Path);parser.add_argument('--test-keychain',type=Path)
    args=parser.parse_args(argv);args.data_dir=args.data_dir.expanduser().resolve()
    if args.preview_origin:
        from urllib.parse import urlsplit
        origin=urlsplit(args.preview_origin)
        main_origin=args.public_origin or 'http://127.0.0.1:'+str(args.port or 3000)
        if args.preview_origin.rstrip('/')==main_origin.rstrip('/') or origin.scheme not in ('https','http') or not origin.hostname or origin.username or origin.password or origin.path not in ('','/') or origin.query or origin.fragment:
            parser.error('Preview must use a separate origin.')
        if origin.scheme!='https' and origin.hostname not in ('localhost','127.0.0.1'):parser.error('Remote preview requires HTTPS.')
    if args.smoke_test:
        from release_smoke import smoke
        try:smoke(args.data_dir,args.result,args.test_keychain);return 0
        except Exception as exc:
            if args.result:
                import traceback
                args.result.parent.mkdir(parents=True,exist_ok=True);args.result.write_text(json.dumps({'result':'FAIL','type':type(exc).__name__,'error':str(exc)[:300],'traceback':traceback.format_exc()}),encoding='utf-8')
            return 1
    from server_auth import ServerAuth
    if args.set_password:
        auth=ServerAuth(args.data_dir)
        password=getpass.getpass(f'Server login password ({auth.min_password_length}+ characters): ')
        if password!=getpass.getpass('Confirm password: '):parser.error('Passwords do not match.')
        auth.set_password(password);return 0
    runtime=args.data_dir/'runtime';runtime.mkdir(parents=True,exist_ok=True)
    if frozen():
        sys.stdout=(runtime/'desktop.log').open('a',encoding='utf-8',buffering=1)
        sys.stderr=(runtime/'desktop-error.log').open('a',encoding='utf-8',buffering=1)
    state_file=runtime/'desktop-server.json'
    try:state=json.loads(state_file.read_text(encoding='utf-8'))
    except (OSError,ValueError):state=None
    if state and probe(state):
        if args.stop:
            req=request.Request(state['origin']+'/api/runtime/shutdown',data=b'{"cancel":false}',headers={'Origin':state['origin'],'X-GPT-Request':'1','Content-Type':'application/json'})
            try:
                with request.build_opener(request.ProxyHandler({})).open(req,timeout=5):pass
            except error.HTTPError as exc:
                print('Server has active work or requires authenticated shutdown; no process was killed.',file=sys.stderr);return 1
            return 0
        if not args.no_browser:webbrowser.open(state.get('public_origin') or state['origin'])
        return 0
    if args.stop:return 0
    import app
    from knowledge import atomic_text
    from agent.processes import WindowsJob
    from types import SimpleNamespace
    try:server=app.create_server(args.port,args.data_dir,host=args.host,public_origin=args.public_origin)
    except app.AppError as exc:
        # A simultaneous double click may have acquired the owner lock just now.
        for _ in range(15):
            try:
                candidate=json.loads(state_file.read_text(encoding='utf-8'))
                if probe(candidate):
                    if not args.no_browser:webbrowser.open(candidate.get('public_origin') or candidate['origin'])
                    return 0
            except (OSError,ValueError):pass
            time.sleep(.1)
        print(exc.message,file=sys.stderr);return 1
    server.desktop_launcher=True;job=WindowsJob(SimpleNamespace(_handle=-1))
    gateway=None
    if args.preview_origin:
        from preview_gateway import PreviewGateway
        try:
            gateway=PreviewGateway(server.agent.router.previews,args.host,args.preview_port,args.preview_origin)
            server.preview_origin=gateway.origin
        except OSError:
            server.server_close();job.close();return 1
    server.process_job_bound=bool(job.handle)
    state=dict(instance_id=server.instance_id,pid=os.getpid(),origin=server.origin,public_origin=server.public_origin,data=str(args.data_dir))
    atomic_text(state_file,json.dumps(state,ensure_ascii=False))
    def stop(*_):threading.Thread(target=server.shutdown,daemon=True).start()
    signal.signal(signal.SIGTERM,stop)
    if not args.no_browser:threading.Timer(.3,lambda:webbrowser.open(server.public_origin)).start()
    try:server.serve_forever()
    except KeyboardInterrupt:pass
    finally:
        if gateway:gateway.close()
        server.server_close()
        try:
            if json.loads(state_file.read_text(encoding='utf-8')).get('instance_id')==server.instance_id:state_file.unlink()
        except (OSError,ValueError):pass
        job.close()
    return 0
if __name__=='__main__':raise SystemExit(main())
