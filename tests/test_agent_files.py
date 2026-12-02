import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import unittest

sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from agent.store import RunStore
from agent.workspaces import Workspaces
from agent.files import Files, digest
from provider import APIError


class FileTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory(dir=os.environ.get('GPT_TEST_TMP'));self.base=Path(self.temp.name)
        self.store=RunStore(self.base/'data');self.projects=Workspaces(self.store,self.base/'data',self.base/'app')
        self.project=self.projects.create('공백 한글 프로젝트');self.root=Path(self.project['root']);self.files=Files(self.store,self.projects)
    def tearDown(self):
        if hasattr(self,'router'):self.router.close()
        self.temp.cleanup()
    def test_compare_and_swap_preserves_other_writer(self):
        first=self.files.write(self.project['id'],'src/한글 file.py','print(1)\n')
        second=self.files.write(self.project['id'],'src/한글 file.py','print(2)\n',first['content_hash'])
        with self.assertRaises(APIError) as raised:self.files.write(self.project['id'],'src/한글 file.py','lost\n',first['content_hash'])
        self.assertEqual(raised.exception.status,409)
        self.assertEqual((self.root/'src/한글 file.py').read_text(),'print(2)\n')
        self.assertIn('+print(2)',second['diff'])
    def test_file_pages_cover_nested_paths_without_duplicates(self):
        for name in ('one.txt','two.txt','src/a.py','src/b.py','src/deep/c.py'):self.files.write(self.project['id'],name,'x')
        paths=[];cursor=None
        while True:
            page=self.files.listing(self.project['id'],limit=2,cursor=cursor);paths.extend(e['path'] for e in page['files']);cursor=page['next_cursor']
            if not cursor:break
        self.assertEqual(len(paths),len(set(paths)));self.assertEqual(set(paths),{'one.txt','two.txt','src','src/a.py','src/b.py','src/deep','src/deep/c.py'})
    def test_patch_keeps_bom_crlf_and_requires_unique_match(self):
        target=self.root/'main.txt';original=b'\xef\xbb\xbfhello\r\nworld\r\n';target.write_bytes(original)
        read=self.files.read(self.project['id'],'main.txt')
        self.assertEqual(read['content'],'hello\nworld\n')
        saved=self.files.patch(self.project['id'],'main.txt',[{'old_text':'world','new_text':'한글'}],read['content_hash'])
        self.assertEqual(target.read_bytes(),b'\xef\xbb\xbfhello\r\n'+ '한글\r\n'.encode())
        with self.assertRaises(APIError):self.files.patch(self.project['id'],'main.txt',[{'old_text':'missing','new_text':'bad'}],saved['content_hash'])
    def test_paths_secrets_and_binary_are_not_text_inputs(self):
        for name in ('../escape.txt','.git/config','.GIT/config','.env','.npmrc','keys/private.pem','x.txt:secret'):
            with self.subTest(name=name),self.assertRaises(APIError):self.files.write(self.project['id'],name,'bad')
        self.files.write(self.project['id'],'image.bin',None,binary=b'\0\1\2')
        with self.assertRaises(APIError):self.files.read(self.project['id'],'image.bin')
        self.assertFalse((self.root.parent/'escape.txt').exists())
    def test_parallel_writes_only_one_version_wins(self):
        saved=self.files.write(self.project['id'],'counter','start')
        outcomes=[];barrier=threading.Barrier(2)
        def write(text):
            barrier.wait()
            try:self.files.write(self.project['id'],'counter',text,saved['content_hash']);outcomes.append('ok')
            except APIError:outcomes.append('conflict')
        a=threading.Thread(target=write,args=('a',));b=threading.Thread(target=write,args=('b',));a.start();b.start();a.join();b.join()
        self.assertCountEqual(outcomes,['ok','conflict'])
    def test_junction_or_symlink_cannot_escape(self):
        outside=self.base/'outside';outside.mkdir();(outside/'keep.txt').write_text('preserve')
        link=self.root/'external'
        if os.name=='nt':
            result=subprocess.run(['cmd.exe','/c','mklink','/J',str(link),str(outside)],capture_output=True,creationflags=subprocess.CREATE_NO_WINDOW)
            if result.returncode:self.skipTest('Junction unavailable')
        else:link.symlink_to(outside,target_is_directory=True)
        with self.assertRaises(APIError):self.files.read(self.project['id'],'external/keep.txt')
        with self.assertRaises(APIError):self.files.write(self.project['id'],'external/keep.txt','changed',digest(b'preserve'))
        self.assertEqual((outside/'keep.txt').read_text(),'preserve')

    def test_model_whole_write_requires_all_pages_and_no_redaction(self):
        from types import SimpleNamespace
        from agent.tools import ToolRouter
        from knowledge import KnowledgeVault
        router=ToolRouter(SimpleNamespace(store=self.store,server=SimpleNamespace(vault=KnowledgeVault(self.base/'data'))),self.base/'data',self.base/'app');self.router=router
        run={'id':'test-run','project_id':self.project['id']}
        (self.root/'paged.txt').write_text('a\nb\nc\n',encoding='utf-8')
        result=router.execute('read_file',{'path':'paged.txt','offset':1,'limit':1},run,lambda:False)
        with self.assertRaises(APIError):router.execute('write_file',{'path':'paged.txt','content':'bad','expected_hash':result['content_hash']},run,lambda:False)
        router.execute('read_file',{'path':'paged.txt','offset':2,'limit':2},run,lambda:False)
        router.execute('write_file',{'path':'paged.txt','content':'good','expected_hash':result['content_hash']},run,lambda:False)
        (self.root/'settings.py').write_text('api_key="sk-proj-abcdefghijklmnopqrstuvwxyz0123456789"',encoding='utf-8')
        secret=router.execute('read_file',{'path':'settings.py','offset':1,'limit':100},run,lambda:False)
        self.assertTrue(secret['redacted'])
        with self.assertRaises(APIError):router.execute('write_file',{'path':'settings.py','content':secret['content'],'expected_hash':secret['content_hash']},run,lambda:False)
