import os
import io
import socket
from types import SimpleNamespace
from pathlib import Path
import sys
import tempfile
import time
import re
import unittest
from unittest.mock import patch
from urllib.request import urlopen

sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from agent.store import RunStore
from agent.files import Files
from agent.workspaces import Workspaces
from agent.processes import Processes
from agent.preview import Previews
from agent.browser import Browser
from agent.web import destination,fetch
from provider import APIError


class NetworkTests(unittest.TestCase):
    def test_redirect_private_binary_oversize_and_timeout(self):
        class Response:
            def __init__(self,status=200,headers=None,body=b'OK'):self.status=status;self.headers=headers or {'Content-Type':'text/plain'};self.body=io.BytesIO(body)
            def getheader(self,key,default=None):return self.headers.get(key,default)
            def read(self,size):return self.body.read(size)
        public=SimpleNamespace(scheme='https',hostname='example.com',path='/',query='')
        def location(url):
            if '127.0.0.1' in url:raise APIError('private',403)
            return public,'93.184.216.34',443
        for response in (Response(headers={'Content-Type':'image/png'}),Response(body=b'a'*2000001),Response(302,{'Location':'http://127.0.0.1/private'})):
            conn=SimpleNamespace(request=lambda *a,**k:None,getresponse=lambda:response,close=lambda:None)
            with patch('agent.web.destination',side_effect=location),patch('agent.web.connection',return_value=conn),self.assertRaises(APIError):fetch('https://example.com',1000)
        conn=SimpleNamespace(request=lambda *a,**k:(_ for _ in ()).throw(socket.timeout()),close=lambda:None)
        with patch('agent.web.destination',side_effect=location),patch('agent.web.connection',return_value=conn),self.assertRaises(APIError):fetch('https://example.com',1000)

    def test_private_and_mixed_dns_are_rejected(self):
        for url in ('http://127.0.0.1/','http://169.254.169.254/','file:///etc/passwd','https://user:password@example.com/'):
            with self.subTest(url=url),self.assertRaises(APIError):destination(url)
        with patch('socket.getaddrinfo',return_value=[(2,1,6,'',('8.8.8.8',80)),(2,1,6,'',('127.0.0.1',80))]),self.assertRaises(APIError):destination('http://example.com')
    def test_preview_click_screenshot_and_project_isolation(self):
        with tempfile.TemporaryDirectory(dir=os.environ.get('GPT_TEST_TMP')) as tmp:
            base=Path(tmp);store=RunStore(base/'data');projects=Workspaces(store,base/'data',base/'app');files=Files(store,projects)
            project=projects.create('browser check');other=projects.create('isolated');pid=project['id']
            files.write(pid,'index.html','<!doctype html><title>Game check</title><button id="play" onclick="document.querySelector(\'#score\').textContent=\'1\'">Play</button><p id="score">0</p>')
            processes=Processes(store,files);previews=Previews(files,processes);browser=Browser(store,previews,projects)
            try:
                preview=previews.open(pid);self.assertIn(b'Game check',urlopen(preview['url']).read())
                first=browser.call('browser_open',{'url':preview['url']},pid);self.assertEqual(first['title'],'Game check')
                after=browser.call('browser_click',{'selector':'#play'},pid);self.assertIn('1',after['text']);self.assertEqual(after['page_errors'],[])
                shot=browser.call('browser_screenshot',{},pid);self.assertTrue(Path(browser.artifact(shot['artifact_id'])['path']).read_bytes().startswith(b'\x89PNG'))
                with self.assertRaises(APIError):browser.call('browser_open',{'url':preview['url']},other['id'])
                result=browser.call('browser_evaluate',{'script':"async()=>{try {await fetch('http://127.0.0.1:3000/api/settings'); return 'LEAK'} catch(e){return 'BLOCKED'}}"},pid)
                self.assertEqual(result['result'],'BLOCKED')
            finally:browser.close();previews.close();processes.close()

    def test_owned_dev_server_absolute_assets_and_post(self):
        with tempfile.TemporaryDirectory(dir=os.environ.get('GPT_TEST_TMP')) as tmp:
            base=Path(tmp);store=RunStore(base/'data');projects=Workspaces(store,base/'data',base/'app');files=Files(store,projects)
            project=projects.create('dev server');pid=project['id'];processes=Processes(store,files);previews=Previews(files,processes);browser=Browser(store,previews,projects)
            script='''from http.server import BaseHTTPRequestHandler,HTTPServer
from socketserver import TCPServer
class Server(HTTPServer):
 def server_bind(self):
  TCPServer.server_bind(self);self.server_name='127.0.0.1';self.server_port=self.server_address[1]
class H(BaseHTTPRequestHandler):
 def log_message(self,*a): pass
 def do_GET(self):
  body=b"<!doctype html><title>Dev Server</title><p id='value'>ready</p><script src='/asset.js'></script>" if self.path=='/index.html' else b"document.querySelector('#value').textContent='asset loaded';"
  self.send_response(200);self.send_header('Content-Type','text/html' if self.path=='/index.html' else 'text/javascript');self.end_headers();self.wfile.write(body)
 def do_POST(self):
  body=self.rfile.read(int(self.headers.get('Content-Length',0)));self.send_response(200);self.end_headers();self.wfile.write(body)
s=Server(('127.0.0.1',0),H);print(s.server_port,flush=True);s.serve_forever()
'''
            files.write(pid,'server.py',script)
            command=processes.start(pid,'dev',[sys.executable,'-u','server.py'],background=True,timeout_seconds=60)
            try:
                end=time.monotonic()+5
                while not command['stdout'].strip() and command['status'] in ('running','prepared') and time.monotonic()<end:command=processes.poll(command['id'],1)
                self.assertTrue(command['stdout'].strip(),{'status':command['status'],'stderr':command['stderr']})
                port=int(command['stdout'].strip());preview=previews.open(pid,'index.html',command['id'],port)
                result=browser.call('browser_open',{'url':preview['url']},pid);self.assertEqual(result['title'],'Dev Server')
                result=browser.call('browser_evaluate',{'script':"async()=>{await new Promise(r=>setTimeout(r,100));return {text:document.querySelector('#value').textContent,post:await (await fetch('/echo',{method:'POST',body:'POST_OK'})).text()}}"},pid)
                self.assertIn('asset loaded',result['result']);self.assertIn('POST_OK',result['result'])
                with self.assertRaises(APIError):previews.open(pid,'index.html',command['id'],port+1)
            finally:browser.close();previews.close();processes.close()

if __name__=='__main__':unittest.main()
