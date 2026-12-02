import json
import os
from pathlib import Path
import sys
import tempfile
import threading
import time
import unittest
from urllib import request
from uuid import uuid4

sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
import app
from test_agent import FakeTransport


@unittest.skipUnless(os.name=='nt','Windows app')
class AgentHTTPTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory(dir=os.environ.get('GPT_TEST_TMP'))
        self.server=app.ChatServer(0,Path(self.temp.name)); self.transport=FakeTransport()
        self.server.agent.transport=self.transport
        self.thread=threading.Thread(target=self.server.serve_forever,daemon=True);self.thread.start()
        self.opener=request.build_opener(request.ProxyHandler({}))
    def tearDown(self):
        self.transport.release.set();self.server.shutdown();self.server.server_close();self.thread.join(2);self.temp.cleanup()
    def call(self,path,body=None):
        req=request.Request(self.server.origin+path,data=json.dumps(body).encode() if body is not None else None,
            headers={'Content-Type':'application/json','Origin':self.server.origin,'X-GPT-Request':'1'})
        with self.opener.open(req,timeout=5) as r:return json.load(r)
    def start(self,text):
        chat={'id':str(uuid4()),'title':'isolated test','revision':0,'model':'gpt-6.1-sol','reasoning_effort':'xhigh',
              'messages':[{'id':str(uuid4()),'role':'user','content':text,'status':'complete'},
                          {'id':str(uuid4()),'role':'assistant','content':'','status':'pending'}]}
        chat=self.call('/api/chats/save',{'chat':chat})['chat']
        return self.call('/api/runs',{'chat_id':chat['id'],'answer_id':chat['messages'][-1]['id'],'revision':chat['revision']})['run']
    def test_stream_disconnect_does_not_cancel_and_replay_uses_sequence(self):
        run=self.start('hold');self.assertTrue(self.transport.entered.wait(2))
        with self.opener.open(self.server.origin+'/api/runs/'+run['id']+'/events',timeout=5) as stream:
            first=stream.readline();self.assertTrue(first.startswith(b'id:'))
        self.assertEqual(self.call('/api/runtime')['active_runs'],1)
        self.transport.release.set()
        end=time.monotonic()+5
        while time.monotonic()<end and self.call('/api/runtime')['active_runs']:time.sleep(.03)
        with self.opener.open(self.server.origin+'/api/runs/'+run['id']+'/events?after=1',timeout=5) as stream:
            ids=[int(line[4:]) for line in stream.read().decode().splitlines() if line.startswith('id: ')]
        self.assertTrue(ids and min(ids)>1)
        saved=self.call('/api/chats/get?id='+run['chat_id'])
        self.assertTrue(saved['chat']['messages'][-1]['content'].startswith('완료'))
        self.assertIn('/api/evidence/',saved['chat']['messages'][-1]['content'])
        self.assertNotIn('history',self.call('/api/runs/'+run['id'])['run'])
    def test_cancel_endpoint_only_stops_target(self):
        held=self.start('hold');self.assertTrue(self.transport.entered.wait(2))
        fast=self.start('fast')
        self.call('/api/runs/'+held['id']+'/cancel',{})
        end=time.monotonic()+5
        while time.monotonic()<end and self.call('/api/runtime')['active_runs']:time.sleep(.03)
        self.assertEqual(self.call('/api/runs/'+held['id'])['run']['status'],'cancelled')
        self.assertEqual(self.call('/api/runs/'+fast['id'])['run']['status'],'completed')

    def test_manual_command_still_returns_before_completion_for_log_and_stop_controls(self):
        project=self.server.agent.router.projects.create('manual control')
        result=self.call('/api/commands/start',{'project_id':project['id'],'argv':[sys.executable,'-c',
            'import time;time.sleep(2.4);print("MANUAL_OK")'],'background':False,'timeout_seconds':10})
        self.assertFalse(result['finished'])
        final=self.server.agent.router.processes.poll(result['id'],20)
        self.assertEqual(final['exit_code'],0);self.assertIn('MANUAL_OK',final['stdout'])
