"""Public web reads with pinned DNS and a browser egress proxy."""
import base64
import gzip
import http.client
from http.server import BaseHTTPRequestHandler
from http_runtime import LocalHTTPServer as ThreadingHTTPServer
from html.parser import HTMLParser
import ipaddress
import select
import socket
import threading
from urllib.parse import urlsplit, urljoin

from provider import APIError
from runtime_paths import tls_context
from .store import now


def destination(url, allowed=None):
    try:
        parsed=urlsplit(url)
        if parsed.scheme not in ('http','https') or not parsed.hostname or parsed.username or parsed.password:
            raise ValueError()
        port=parsed.port or (443 if parsed.scheme=='https' else 80)
        host=parsed.hostname.encode('idna').decode('ascii')
        addresses=list(dict.fromkeys(r[4][0] for r in socket.getaddrinfo(host,port,type=socket.SOCK_STREAM)))
    except (ValueError,UnicodeError,OSError):raise APIError('웹 주소 또는 DNS를 확인하세요.') from None
    own=bool(allowed and allowed(parsed.scheme,host,port))
    if not addresses or (not own and any(not ipaddress.ip_address(a).is_global for a in addresses)):
        raise APIError('공개 인터넷 주소 또는 이 프로젝트의 미리보기만 접근할 수 있습니다.',403)
    return parsed,addresses[0],port


def connection(parsed,ip,port):
    cls=http.client.HTTPSConnection if parsed.scheme=='https' else http.client.HTTPConnection
    result=cls(parsed.hostname,port,timeout=25,**({'context':tls_context()} if parsed.scheme=='https' else {}))
    result._create_connection=lambda address,timeout,*args,**kwargs:socket.create_connection((ip,port),timeout)
    return result


class Text(HTMLParser):
    def __init__(self):super().__init__();self.parts=[];self.title=[];self.hidden=0;self.in_title=False
    def handle_starttag(self,tag,attrs):
        if tag in ('script','style','noscript','svg'):self.hidden+=1
        if tag=='title':self.in_title=True
        if tag in ('p','div','br','li','h1','h2','h3','tr'):self.parts.append('\n')
    def handle_endtag(self,tag):
        if tag in ('script','style','noscript','svg'):self.hidden=max(0,self.hidden-1)
        if tag=='title':self.in_title=False
    def handle_data(self,data):
        if self.in_title:self.title.append(data)
        if not self.hidden:self.parts.append(data)


def fetch(url,max_chars=24000):
    if type(max_chars) is not int or not 100<=max_chars<=100000:raise APIError('웹 본문 한도를 확인하세요.')
    for _ in range(6):
        parsed,ip,port=destination(url);conn=connection(parsed,ip,port)
        try:
            conn.request('GET',(parsed.path or '/')+('?' + parsed.query if parsed.query else ''),headers={'User-Agent':'GPTLocal/2.0','Accept':'text/html,text/plain,application/json','Accept-Encoding':'identity'})
            response=conn.getresponse()
            if response.status in (301,302,303,307,308):
                target=response.getheader('Location')
                if not target:raise APIError('웹 리디렉션 주소가 없습니다.')
                url=urljoin(url,target);continue
            if response.status>=400:raise APIError('웹 서버 응답: '+str(response.status),502)
            mime=response.getheader('Content-Type','').lower()
            if not any(s in mime for s in ('text/','json','xml')):raise APIError('텍스트 페이지를 사용하세요.')
            raw=response.read(2_000_001)
            if len(raw)>2_000_000:raise APIError('웹 페이지가 너무 큽니다.',413)
            if response.getheader('Content-Encoding','').lower()=='gzip':
                import io
                with gzip.GzipFile(fileobj=io.BytesIO(raw)) as zipped:raw=zipped.read(2_000_001)
                if len(raw)>2_000_000:raise APIError('웹 페이지 압축 해제 한도를 초과했습니다.',413)
            text=raw.decode('utf-8',errors='replace');title=''
            if 'html' in mime:
                parser=Text();parser.feed(text);title=''.join(parser.title).strip();text=''.join(parser.parts)
            return {'url':url,'title':title,'content_type':mime,'http_status':response.status,'fetched_at':now(),'text':text[:max_chars],'truncated':len(text)>max_chars,'source_type':'untrusted_web'}
        except (OSError,http.client.HTTPException):raise APIError('웹 페이지에 연결하지 못했습니다.',502) from None
        finally:conn.close()
    raise APIError('웹 리디렉션이 너무 많습니다.')


class EgressProxy:
    """Chromium HTTP/CONNECT egress. Redirects cannot bypass destination checks."""
    def __init__(self,allowed,internet=lambda _:True):
        from secrets import token_urlsafe
        self.credentials={};self.allowed=allowed
        owner=self
        class Handler(BaseHTTPRequestHandler):
            protocol_version='HTTP/1.1'
            def log_message(self,*args):pass
            def do_CONNECT(self):self.forward(True)
            def do_GET(self):self.forward()
            def do_POST(self):self.forward()
            def do_PUT(self):self.forward()
            def do_DELETE(self):self.forward()
            def do_PATCH(self):self.forward()
            def do_HEAD(self):self.forward()
            def do_OPTIONS(self):self.forward()
            def forward(self,tunnel=False):
                auth=self.headers.get('Proxy-Authorization','')
                project=owner.credentials.get(auth)
                if not project:
                    self.send_response(407);self.send_header('Proxy-Authenticate','Basic realm="GPTLocal"');self.send_header('Content-Length','0');self.end_headers();return
                upstream=None
                try:
                    url='https://'+self.path if tunnel else self.path
                    parsed,ip,port=destination(url,lambda scheme,host,p:owner.allowed(project,scheme,host,p))
                    if not owner.allowed(project,parsed.scheme,parsed.hostname,port) and not internet(project):raise APIError('인터넷 연결이 꺼져 있습니다.',403)
                    if tunnel:
                        upstream=socket.create_connection((ip,port),20)
                        self.send_response(200);self.end_headers();self.wfile.flush()
                        self.connection.settimeout(60);upstream.settimeout(60)
                        while True:
                            readable,_,_=select.select([self.connection,upstream],[],[],60)
                            if not readable:break
                            for source in readable:
                                data=source.recv(65536)
                                if not data:return
                                (upstream if source is self.connection else self.connection).sendall(data)
                    else:
                        size=int(self.headers.get('Content-Length','0'))
                        if size<0 or size>10_000_000 or self.headers.get('Transfer-Encoding'):raise APIError('브라우저 요청 한도를 초과했습니다.')
                        body=self.rfile.read(size) if size else None
                        headers={k:v for k,v in self.headers.items() if k.lower() not in ('proxy-authorization','proxy-connection','connection','host')}
                        upstream=connection(parsed,ip,port)
                        upstream.request(self.command,(parsed.path or '/')+('?' + parsed.query if parsed.query else ''),body,headers)
                        response=upstream.getresponse();self.send_response(response.status)
                        for k,v in response.getheaders():
                            if k.lower() not in ('transfer-encoding','connection','content-length'):self.send_header(k,v)
                        self.send_header('Connection','close');self.end_headers();self.close_connection=True
                        total=0
                        while True:
                            chunk=response.read(65536)
                            if not chunk:break
                            total+=len(chunk)
                            if total>50_000_000:break
                            self.wfile.write(chunk)
                except (OSError,ValueError,APIError,http.client.HTTPException):
                    try:self.send_error(403,'Destination unavailable')
                    except OSError:pass
                finally:
                    if upstream:upstream.close()
        self.server=ThreadingHTTPServer(('127.0.0.1',0),Handler);self.server.daemon_threads=True
        threading.Thread(target=self.server.serve_forever,daemon=True).start()
        self.secret=token_urlsafe(32)
    def credentials_for(self,project):
        password=self.secret
        auth='Basic '+base64.b64encode((project+':'+password).encode()).decode();self.credentials[auth]=project
        return {'server':'http://127.0.0.1:'+str(self.server.server_port),'username':project,'password':password}
    def close(self):self.server.shutdown();self.server.server_close()
