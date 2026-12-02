"""Separate loopback origins for generated project previews."""
from http.server import BaseHTTPRequestHandler
from http_runtime import LocalHTTPServer as ThreadingHTTPServer
from http.cookies import SimpleCookie
import http.client
import mimetypes
import threading
from urllib.parse import unquote,urlsplit
from secrets import token_urlsafe
from pathlib import Path
import sys

from provider import APIError


def packages():
    path=Path(__file__).resolve().parents[1]/'.runtime'/'packages'
    if str(path) not in sys.path:sys.path.insert(0,str(path))


class Previews:
    def __init__(self,files,processes):self.files=files;self.processes=processes;self.entries={};self.lock=threading.RLock()
    def open(self,project_id,path='index.html',command_id=None,port=None):
        self.files.projects.get(project_id)
        if command_id:
            command=self.processes.result(command_id)
            if command['project_id']!=project_id or command['status']!='running':raise APIError('실행 중인 프로젝트 서버를 선택하세요.')
            if type(port) is not int or not 1024<=port<=65535:raise APIError('개발 서버 포트를 확인하세요.')
            packages()
            try:
                import psutil
                parent=psutil.Process(command['pid']);owned=[parent,*parent.children(recursive=True)]
                listening=False
                for process in owned:
                    try:listening|=any(c.status=='LISTEN' and c.laddr.port==port for c in process.net_connections(kind='tcp'))
                    except (psutil.NoSuchProcess,psutil.AccessDenied):continue
                if not listening:raise APIError('이 명령이 소유한 수신 포트가 아닙니다.',403)
            except ImportError:raise APIError('브라우저 구성 요소를 설치하세요.') from None
        else:
            target=self.files.path(project_id,path)
            if not target.is_file():raise APIError('미리보기 파일이 없습니다.',404)
        token=token_urlsafe(24);owner=self
        class Handler(BaseHTTPRequestHandler):
            def log_message(self,*args):pass
            def do_GET(self):self.serve()
            def do_HEAD(self):self.serve(True)
            def do_POST(self):self.serve()
            def do_PUT(self):self.serve()
            def do_PATCH(self):self.serve()
            def do_DELETE(self):self.serve()
            def do_OPTIONS(self):self.serve()
            def serve(self,head=False):
                parsed=urlsplit(self.path);prefix='/'+token+'/'
                expected='127.0.0.1:'+str(self.server.server_port)
                cookie_name='gpt-preview-'+str(self.server.server_port);cookie=SimpleCookie()
                try:cookie.load(self.headers.get('Cookie',''))
                except Exception:self.send_error(404);return
                signed=parsed.path.startswith(prefix)
                authenticated=cookie.get(cookie_name) and cookie[cookie_name].value==token
                if self.headers.get('Host')!=expected or not (signed or authenticated):self.send_error(404);return
                if not signed and self.headers.get('Sec-Fetch-Site')!='same-origin':self.send_error(403);return
                if self.headers.get('Origin') not in (None,'http://'+expected):self.send_error(403);return
                relative=unquote(parsed.path[len(prefix):] if signed else parsed.path.lstrip('/')) or path
                try:
                    if command_id:
                        current=owner.processes.result(command_id)
                        if current['status']!='running':raise APIError('개발 서버가 종료됐습니다.')
                        conn=http.client.HTTPConnection('127.0.0.1',port,timeout=15)
                        try:
                            size=int(self.headers.get('Content-Length','0'))
                            if not 0<=size<=10_000_000 or self.headers.get('Transfer-Encoding'):raise APIError('요청 크기를 확인하세요.')
                            body=self.rfile.read(size) if size else None
                            headers={'Host':'127.0.0.1:'+str(port)}
                            for key in ('Content-Type','Accept','Accept-Language'):
                                if self.headers.get(key):headers[key]=self.headers[key]
                            conn.request(self.command,'/'+relative+('?' + parsed.query if parsed.query else ''),body,headers)
                            response=conn.getresponse();data=response.read(20_000_001);mime=response.getheader('Content-Type','application/octet-stream');status=response.status
                        finally:conn.close()
                    else:
                        if self.command not in ('GET','HEAD'):raise APIError('정적 미리보기는 읽기만 지원합니다.')
                        target=owner.files.path(project_id,relative)
                        if target.is_dir():target=owner.files.path(project_id,relative.rstrip('/')+'/index.html')
                        if target.stat().st_size>20_000_000:raise APIError('미리보기 파일이 너무 큽니다.')
                        data=target.read_bytes();mime=mimetypes.guess_type(target.name)[0] or 'application/octet-stream';status=200
                    if len(data)>20_000_000:raise APIError('미리보기 한도를 초과했습니다.')
                    self.send_response(status);self.send_header('Content-Type',mime);self.send_header('Content-Length',str(len(data)));self.send_header('X-Content-Type-Options','nosniff');self.send_header('Cache-Control','no-store')
                    if signed:self.send_header('Set-Cookie',cookie_name+'='+token+'; Path=/; HttpOnly; SameSite=Strict')
                    self.end_headers()
                    if not head:self.wfile.write(data)
                except (APIError,OSError,http.client.HTTPException):self.send_error(404)
        server=ThreadingHTTPServer(('127.0.0.1',0),Handler);server.daemon_threads=True
        threading.Thread(target=server.serve_forever,daemon=True).start()
        entry={'project_id':project_id,'url':'http://127.0.0.1:'+str(server.server_port)+'/'+token+'/'+path.lstrip('/'),'port':server.server_port,'server':server,'path':path,'command_id':command_id}
        with self.lock:
            previous=self.entries.get(project_id);self.entries[project_id]=entry
        if previous:previous['server'].shutdown();previous['server'].server_close()
        return self.public(entry)
    def allowed(self,project,scheme,host,port):
        entry=self.entries.get(project)
        return bool(entry and scheme=='http' and host=='127.0.0.1' and entry['port']==port)
    def public(self,entry):
        result={k:v for k,v in entry.items() if k!='server'}
        if getattr(self,'public_origin',None):result['public_url']=self.public_origin+urlsplit(entry['url']).path
        return result
    def get(self,project):return self.public(self.entries[project]) if project in self.entries else None
    def close(self):
        for entry in self.entries.values():entry['server'].shutdown();entry['server'].server_close()
