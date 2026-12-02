import json
import os
from pathlib import Path
import sys
import tempfile
import threading
import unittest
from urllib import request,error
from uuid import uuid4

sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
import app
from test_agent import FakeTransport

class ChatManagementHTTPTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory(dir=os.environ.get('GPT_TEST_TMP'))
        self.server=app.ChatServer(0,Path(self.temp.name));self.server.agent.transport=FakeTransport()
        self.thread=threading.Thread(target=self.server.serve_forever,daemon=True);self.thread.start()
        self.opener=request.build_opener(request.ProxyHandler({}))
    def tearDown(self):
        self.server.agent.transport.release.set();self.server.shutdown();self.server.server_close();self.thread.join(2);self.temp.cleanup()
    def api(self,path,body=None):
        req=request.Request(self.server.origin+path,data=json.dumps(body).encode() if body is not None else None,
            headers={'Origin':self.server.origin,'X-GPT-Request':'1','Content-Type':'application/json'})
        with self.opener.open(req,timeout=5) as r:return json.load(r)
    def chat(self,text='Original',pending=False):
        value=dict(id=str(uuid4()),revision=0,title='Original',shared=False,messages=[
            dict(id=str(uuid4()),role='user',content=text,status='complete')])
        if pending:value['messages'].append(dict(id=str(uuid4()),role='assistant',content='',status='pending'))
        return self.api('/api/chats/save',{'chat':value})['chat']
    def change(self,chat,changes,version=0):
        return self.api('/api/chats/preferences',dict(chat_id=chat['id'],expected_version=version,changes=changes))['preferences']
    def test_archive_restore_and_existing_raw_source(self):
        chat=self.chat();before=self.server.vault.path(chat['id']).read_bytes()
        self.change(chat,dict(archived=True))
        self.assertEqual(self.api('/api/chats')['chats'],[])
        self.assertEqual(self.api('/api/chats/archived')['chats'][0]['id'],chat['id'])
        direct=self.api('/api/chats/get?id='+chat['id'])['chat'];self.assertTrue(direct['archived'])
        self.assertEqual(self.server.vault.path(chat['id']).read_bytes(),before)
        with self.assertRaises(error.HTTPError) as exc:self.api('/api/chats/save',dict(chat=direct))
        self.assertEqual(exc.exception.code,409)
        self.change(chat,dict(archived=False),1);self.assertEqual(len(self.api('/api/chats')['chats']),1)
    def test_busy_chat_can_rename_pin_but_not_archive_or_delete(self):
        chat=self.chat('hold',True);run=self.api('/api/runs',dict(chat_id=chat['id'],answer_id=chat['messages'][-1]['id'],revision=chat['revision']))['run']
        self.assertTrue(self.server.agent.transport.entered.wait(2));before=self.server.vault.path(chat['id']).read_bytes()
        prefs=self.change(chat,dict(title='Busy renamed',pinned=True));self.assertTrue(prefs['pinned'])
        self.assertEqual(self.server.vault.path(chat['id']).read_bytes(),before)
        for path,body in (
            ('/api/chats/preferences',dict(chat_id=chat['id'],expected_version=1,changes=dict(archived=True))),
            ('/api/chats/archive',dict(chats=[dict(id=chat['id'],revision=chat['revision'])]))):
            with self.assertRaises(error.HTTPError) as exc:self.api(path,body)
            self.assertEqual(exc.exception.code,409)
        self.assertNotEqual(self.api('/api/runs/'+run['id'])['run']['status'],'cancelled')
    def test_stale_save_preserves_server_title_and_metadata_versions(self):
        chat=self.chat();self.change(chat,dict(title='<b>새 이름</b>',pinned=True))
        saved=self.api('/api/chats/save',dict(chat=chat))['chat']
        self.assertEqual(saved['title'],'<b>새 이름</b>');self.assertTrue(saved['pinned'])
        with self.assertRaises(error.HTTPError) as exc:self.change(chat,dict(title='Lost'))
        self.assertEqual(exc.exception.code,409)
        self.assertEqual(self.api('/api/chats')['chats'][0]['title'],'<b>새 이름</b>')
    def test_delete_archived_chat_preserves_trash_and_does_not_reappear(self):
        chat=self.chat();self.change(chat,dict(archived=True))
        self.api('/api/chats/archive',dict(chats=[dict(id=chat['id'],revision=chat['revision'])]))
        self.assertEqual(self.api('/api/chats/archived')['chats'],[])
        self.assertTrue(list((Path(self.temp.name)/'trash').glob(chat['id']+'-*.md')))
    def test_metadata_validation_returns_user_error(self):
        chat=self.chat()
        for change in (dict(title=''),dict(pinned='yes'),dict(archived=1),dict(messages=[])):
            with self.assertRaises(error.HTTPError) as exc:self.change(chat,change)
            self.assertEqual(exc.exception.code,400)

if __name__=='__main__':unittest.main()
