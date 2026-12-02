import json
import os
from pathlib import Path
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch
from urllib import request,error
from urllib.parse import urlsplit

sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
import app
from provider import APIError
from runtime_paths import default_data_dir,coding_python
from server_auth import ServerAuth

class PlatformTests(unittest.TestCase):
    def test_data_override_and_frozen_interpreter_not_reused(self):
        with patch.dict(os.environ,{'GPT_LOCAL_DATA_DIR':str(Path.home()/'gpt-test-only')}):
            self.assertEqual(default_data_dir(),Path.home()/'gpt-test-only')
        with patch('runtime_paths.frozen',return_value=True),patch('runtime_paths.shutil.which',return_value=sys.executable):
            self.assertIsNone(coding_python())

    def test_native_secret_persistence_and_isolation(self):
        with tempfile.TemporaryDirectory() as temp:
            keychain=os.environ.get('GPT_TEST_KEYCHAIN') if sys.platform=='darwin' else None
            if sys.platform=='darwin' and not keychain:self.skipTest('Isolated native keychain required')
            store=app.SecretStore(Path(temp),'platform-test.dpapi',keychain_path=keychain)
            try:
                store.save('sk-PLATFORM-DISPOSABLE-TEST-KEY')
                self.assertEqual(store.load(),'sk-PLATFORM-DISPOSABLE-TEST-KEY')
                self.assertNotIn(b'sk-PLATFORM',store.path.read_bytes())
                store.save('sk-PLATFORM-DISPOSABLE-UPDATED-KEY')
                self.assertEqual(store.load(),'sk-PLATFORM-DISPOSABLE-UPDATED-KEY')
                if sys.platform.startswith('linux'):
                    self.assertEqual(store.path.stat().st_mode&0o777,0o600)
                    store.path.write_bytes(store.path.read_bytes()[:-1]+b'X')
                    with self.assertRaises(APIError):store.load()
                    self.assertTrue(store.path.exists())
            finally:store.delete()

    def test_portable_pdf_text_labels_bookmarks_and_encryption(self):
        import pymupdf
        from integrations.hallucheck.documents import _parse_pdf_portable
        with tempfile.TemporaryDirectory() as temp:
            path=Path(temp)/'test.pdf';doc=pymupdf.open()
            for text in ('Cover','Preface','Deadline May 1.'):
                doc.new_page().insert_text((50,50),text)
            doc.set_page_labels([{'startpage':0,'style':'r','firstpagenum':1},{'startpage':2,'style':'D','firstpagenum':1}])
            doc.set_toc([[1,'Deadline',3]]);doc.save(path);doc.close()
            parsed=_parse_pdf_portable(path)
            self.assertEqual([c.page_label for c in parsed.chunks],['i','ii','1'])
            self.assertIn('Deadline May 1.',parsed.chunks[2].text)
            self.assertEqual(parsed.sections[0].start_idx,2)
            from pypdf import PdfWriter
            writer=PdfWriter(clone_from=path);writer.encrypt('not-empty');writer.write(Path(temp)/'encrypted.pdf')
            self.assertIn('암호',_parse_pdf_portable(Path(temp)/'encrypted.pdf').unverifiable_reason)

class HostingTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory();self.root=Path(self.temp.name)
        ServerAuth(self.root).set_password('Disposable-test-password-1026')
        self.server=app.ChatServer(0,self.root,public_origin='https://chat.example.test',auth_required=True)
        self.server.agent.router.organizer.set_enabled(False)
        self.thread=threading.Thread(target=self.server.serve_forever,daemon=True);self.thread.start()
        self.opener=request.build_opener(request.ProxyHandler({}));self.cookie=''
    def tearDown(self):
        self.server.shutdown();self.server.server_close();self.thread.join(3);self.temp.cleanup()
    def call(self,path,body=None,**headers):
        defaults={'Host':'chat.example.test','Cookie':self.cookie}
        if body is not None:defaults.update({'Origin':'https://chat.example.test','X-GPT-Request':'1','Content-Type':'application/json'})
        defaults.update(headers)
        req=request.Request(self.server.origin+path,data=json.dumps(body).encode() if body is not None else None,headers=defaults)
        try:response=self.opener.open(req,timeout=5)
        except error.HTTPError as exc:response=exc
        with response:return response.status,response.read(),response.headers
    def test_auth_cookie_csrf_logout_and_no_secrets(self):
        self.assertEqual(self.call('/health')[0],200)
        self.assertEqual(self.call('/api/runtime')[0],401)
        self.assertEqual(self.call('/api/auth/login',{'password':'wrong'})[0],401)
        code,_,headers=self.call('/api/auth/login',{'password':'Disposable-test-password-1026'})
        self.assertEqual(code,200);cookie=headers['Set-Cookie']
        for attribute in ('HttpOnly','SameSite=Strict','Secure'):self.assertIn(attribute,cookie)
        self.cookie=cookie.split(';')[0]
        code,body,_=self.call('/api/runtime');self.assertEqual(code,200);self.assertTrue(json.loads(body)['login_required'])
        self.assertNotIn(b'Disposable-test-password',body)
        self.assertEqual(self.call('/api/settings',{},Origin='https://evil.example')[0],403)
        self.assertEqual(self.call('/api/runtime',Host='evil.example')[0],403)
        self.assertEqual(self.call('/api/auth/logout',{})[0],200)
        self.assertEqual(self.call('/api/runtime')[0],401)
    def test_remote_cannot_start_without_auth_or_https_origin(self):
        for kwargs in ({'host':'0.0.0.0'},{'host':'0.0.0.0','public_origin':'http://example.test'},
                       {'host':'0.0.0.0','public_origin':'https://example.test','auth_required':False},
                       {'host':'127.0.0.1','public_origin':'https://example.test','auth_required':False},
                       {'host':'127.0.0.1','public_origin':'https://example.test'}):
            with self.assertRaises(APIError):app.ChatServer(0,self.root/'other',**kwargs)

    def test_remote_preview_gateway_uses_separate_origin_and_no_app_routes(self):
        from preview_gateway import PreviewGateway
        gateway=PreviewGateway(self.server.agent.router.previews,'127.0.0.1',0,'http://127.0.0.1:1')
        gateway.origin='http://127.0.0.1:'+str(gateway.server_port);gateway.authority='127.0.0.1:'+str(gateway.server_port)
        self.server.agent.router.previews.public_origin=gateway.origin
        try:
            router=self.server.agent.router;project=router.projects.create('Gateway QA');pid=project['id']
            router.files.write(pid,'index.html','<title>PREVIEW_OK</title>')
            router.files.write(pid,'asset.js','ASSET_OK')
            preview=router.previews.open(pid)
            self.assertNotEqual(urlsplit(preview['url']).netloc,urlsplit(preview['public_url']).netloc)
            jar=__import__('http.cookiejar',fromlist=['CookieJar']).CookieJar()
            client=request.build_opener(request.ProxyHandler({}),request.HTTPCookieProcessor(jar))
            with client.open(preview['public_url']) as response:self.assertIn(b'PREVIEW_OK',response.read())
            with client.open(gateway.origin+'/asset.js') as response:self.assertEqual(response.read(),b'ASSET_OK')
            with self.assertRaises(error.HTTPError) as caught:client.open(gateway.origin+'/api/runtime')
            self.assertEqual(caught.exception.code,404)
            with self.assertRaises(error.HTTPError) as caught:client.open(request.Request(preview['public_url'],headers={'Host':'evil.invalid'}))
            self.assertEqual(caught.exception.code,403)
        finally:gateway.close()

    @unittest.skipIf(os.name=='nt','macOS bundle resource symlink layout')
    def test_bundle_resources_symlink_serves_assets_without_path_escape(self):
        framework=self.root/'bundle/Contents/Frameworks';framework.mkdir(parents=True)
        resources=self.root/'bundle/Contents/Resources/static';resources.mkdir(parents=True)
        (resources/'check.js').write_text('BUNDLE_OK',encoding='utf-8')
        (framework/'static').symlink_to(resources,target_is_directory=True)
        (resources.parent/'outside.js').write_text('PRIVATE',encoding='utf-8')
        (resources/'escape.js').symlink_to(resources.parent/'outside.js')
        with patch.object(app,'ROOT',framework):
            self.assertEqual(self.call('/static/check.js')[0:2],(200,b'BUNDLE_OK'))
            self.assertEqual(self.call('/static/escape.js')[0],404)

if __name__=='__main__':unittest.main()
