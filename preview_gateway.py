"""Optional remote preview origin. Never serve generated HTML at the app origin."""
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler
from http_runtime import LocalHTTPServer as ThreadingHTTPServer
import http.client
import threading
from urllib.parse import urlsplit

class PreviewGateway(ThreadingHTTPServer):
    daemon_threads=True
    def __init__(self,previews,host,port,origin):
        self.previews=previews;self.origin=origin.rstrip('/');self.authority=urlsplit(origin).netloc
        super().__init__((host,port),GatewayHandler)
        previews.public_origin=self.origin
        self.thread=threading.Thread(target=self.serve_forever,daemon=True);self.thread.start()
    def close(self):self.shutdown();self.server_close();self.thread.join(3)

class GatewayHandler(BaseHTTPRequestHandler):
    def log_message(self,*_):pass
    def do_GET(self):self.relay()
    def do_HEAD(self):self.relay()
    def do_POST(self):self.relay()
    def do_PUT(self):self.relay()
    def do_PATCH(self):self.relay()
    def do_DELETE(self):self.relay()
    def relay(self):
        try:
            if self.headers.get('Host')!=self.server.authority:self.send_error(403);return
            if self.headers.get('Sec-Fetch-Site')=='cross-site' and self.headers.get('Sec-Fetch-Dest') not in ('iframe','document'):
                self.send_error(403);return
            if self.headers.get('Origin') not in (None,self.server.origin):self.send_error(403);return
            parsed=urlsplit(self.path);parts=parsed.path.lstrip('/').split('/',1)
            with self.server.previews.lock:entries=list(self.server.previews.entries.values())
            by_token={urlsplit(e['url']).path.split('/')[1]:e for e in entries}
            signed=parts[0] in by_token
            token=parts[0] if signed else None
            if not token:
                referer=urlsplit(self.headers.get('Referer',''))
                if referer.scheme+'://'+referer.netloc==self.server.origin:token=referer.path.lstrip('/').split('/')[0]
            if token not in by_token:
                cookie=SimpleCookie();cookie.load(self.headers.get('Cookie',''))
                token=cookie['gpt_remote_preview'].value if 'gpt_remote_preview' in cookie else None
            entry=by_token.get(token)
            if not entry:self.send_error(404);return
            size=int(self.headers.get('Content-Length','0'))
            if not 0<=size<=10_000_000 or self.headers.get('Transfer-Encoding'):self.send_error(413);return
            body=self.rfile.read(size) if size else None
            upstream_path=self.path if signed else '/'+token+'/'+self.path.lstrip('/')
            upstream_origin='http://127.0.0.1:'+str(entry['port'])
            headers={'Host':urlsplit(upstream_origin).netloc,'Sec-Fetch-Site':'same-origin','Origin':upstream_origin}
            for name in ('Content-Type','Accept','Accept-Language'):
                if self.headers.get(name):headers[name]=self.headers[name]
            connection=http.client.HTTPConnection('127.0.0.1',entry['port'],timeout=20)
            try:
                connection.request(self.command,upstream_path,body,headers);response=connection.getresponse();data=response.read(20_000_001)
                if len(data)>20_000_000:self.send_error(413);return
                self.send_response(response.status);self.send_header('Content-Type',response.getheader('Content-Type','application/octet-stream'))
                self.send_header('Content-Length',str(len(data)));self.send_header('Cache-Control','no-store');self.send_header('Referrer-Policy','same-origin')
                self.send_header('X-Content-Type-Options','nosniff')
                if signed:self.send_header('Set-Cookie','gpt_remote_preview='+token+'; HttpOnly; SameSite=Strict; Path=/'+('; Secure' if self.server.origin.startswith('https:') else ''))
                self.end_headers()
                if self.command!='HEAD':self.wfile.write(data)
            finally:connection.close()
        except (OSError,ValueError,http.client.HTTPException):self.send_error(502)
