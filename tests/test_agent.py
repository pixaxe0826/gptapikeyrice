"""Native runner contract tests, using isolated records and deterministic providers."""
import io
import json
import os
from pathlib import Path
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from uuid import uuid4
import sys

sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from agent.runner import RunManager, EmptyRouter
from agent.store import RunStore, TERMINAL, OwnerLock
from agent.transport import collect_response
from config import Settings
from knowledge import KnowledgeVault
from provider import APIError


class Upstream(io.BytesIO):
    headers={'Content-Type':'text/event-stream'}


def wire(output, status='completed'):
    value={'type':'response.completed' if status=='completed' else 'response.incomplete',
           'response':{'id':'resp_contract','status':status,'model':'gpt-6.1-sol','output':output,
                       'usage':{'input_tokens':2,'output_tokens':3,'total_tokens':5},
                       'incomplete_details':{'reason':'max_output_tokens'} if status!='completed' else None}}
    return Upstream(('data: '+json.dumps(value)+'\n\n').encode())


class JournalTests(unittest.TestCase):
    def setUp(self): self.temp=tempfile.TemporaryDirectory(dir=os.environ.get('GPT_TEST_TMP'))
    def tearDown(self): self.temp.cleanup()

    def test_owner_lock_rejects_second_runner_without_recovering_live_work(self):
        store=RunStore(Path(self.temp.name));first=OwnerLock(store.directory)
        try:
            with self.assertRaises(APIError):OwnerLock(store.directory)
        finally:first.close()
        second=OwnerLock(store.directory);second.close()

    def test_call_only_response_preserves_encrypted_items(self):
        items=[{'type':'reasoning','id':'rs_1','encrypted_content':'opaque-only','summary':[]},
               {'type':'function_call','call_id':'call_1','name':'echo','arguments':'{"value":1}','status':'completed'}]
        parsed=collect_response(wire(items),lambda _:None,lambda:False)
        self.assertEqual(parsed['items'],items)
        self.assertEqual(parsed['calls'][0]['call_id'],'call_1')

    def test_partial_tool_output_does_not_execute(self):
        with self.assertRaises(APIError) as raised:
            collect_response(wire([{'type':'function_call','call_id':'c','name':'echo','arguments':'{}'}],'incomplete'),lambda _:None,lambda:False)
        self.assertEqual(raised.exception.receipt['usage']['total_tokens'],5)
        with self.assertRaises(APIError):
            collect_response(Upstream(b'data: [DONE]\n\n'),lambda _:None,lambda:False)

    def test_recovery_marks_ambiguous_calls_unknown(self):
        store=RunStore(Path(self.temp.name))
        run,new=store.create('chat','answer','request',{'model':'gpt-6.1-sol','reasoning_effort':'xhigh'},[])
        store.prepare_calls(run['id'],1,[{'call_id':'call','name':'write_file','arguments':'{}'}])
        store.tool_result(run['id'],1,'call','started')
        recovered=store.recover()
        self.assertEqual(len(recovered),1)
        self.assertEqual(store.get(run['id'])['status'],'recovery_required')
        with store.connect() as db:
            self.assertEqual(db.execute('SELECT status FROM tool_calls').fetchone()[0],'unknown')
        duplicate,new=store.create('chat','answer','request',{'model':'ignored'},[])
        self.assertFalse(new)
        self.assertEqual(duplicate['id'],run['id'])


class EchoRouter(EmptyRouter):
    def execute(self,name,args,run,cancelled): return {'value':args['value']}


class FakeTransport:
    def __init__(self): self.entered=threading.Event(); self.release=threading.Event()
    def generate(self,history,config,tools,instructions,on_delta,cancelled,set_upstream,purpose='tool_loop'):
        question=next(m['content'] for m in history if m.get('role')=='user')
        if question=='hold':
            self.entered.set()
            while not self.release.wait(.02):
                if cancelled():
                    from agent.transport import Cancelled
                    raise Cancelled()
        tool_results=[m for m in history if m.get('type')=='function_call_output']
        if config.get('evidence_required') and any(t.get('name')=='finish_answer' for t in tools):
            previous=[json.loads(m['output']) for m in tool_results]
            observed=next((p for p in previous if p.get('evidence') and p.get('platform')),None)
            if observed:
                name='finish_answer';arguments={'sections':[{'text':'완료','kind':'observed','evidence':[
                    {'id':observed['evidence'][0]['id'],'quote':observed['platform'],'historical':False}]}]}
            else:name='runtime_info';arguments={}
            call={'type':'function_call','name':name,'call_id':'fixture_'+str(len(tool_results)),
                  'arguments':json.dumps(arguments)}
            return {'id':'resp_'+str(uuid4()),'items':[call],'calls':[call],'text':'','model':config['model'],
                    'usage':{'input_tokens':2,'output_tokens':3,'total_tokens':5}}
        if question=='twice' and len(tool_results)<2:
            index=len(tool_results)
            call={'type':'function_call','name':'echo','call_id':'call_'+str(index),'arguments':json.dumps({'value':index})}
            items=[call]; calls=[call]; text=''
        else:
            text='완료'; items=[{'type':'message','role':'assistant','content':[{'type':'output_text','text':text}]}]; calls=[]; on_delta(text)
        return {'id':'resp_'+str(uuid4()),'items':items,'calls':calls,'text':text,'model':config['model'],
                'usage':{'input_tokens':2,'output_tokens':3,'total_tokens':5}}


class RunnerTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory(dir=os.environ.get('GPT_TEST_TMP')); root=Path(self.temp.name)
        self.receipts=[]
        self.server=SimpleNamespace(vault=KnowledgeVault(root),settings=Settings(root),store=None,
            state_lock=threading.RLock(),active_chats=set(),usage=SimpleNamespace(record=lambda *a:self.receipts.append(a)))
        self.transport=FakeTransport(); self.manager=RunManager(self.server,root,self.transport,EchoRouter())
    def tearDown(self): self.transport.release.set(); self.manager.close(); self.temp.cleanup()
    def create(self,text):
        chat={'id':str(uuid4()),'title':text,'revision':0,'shared':True,'concepts':[],'model':'gpt-6.1-sol','reasoning_effort':'xhigh',
              'messages':[{'id':str(uuid4()),'role':'user','content':text,'status':'complete'},
                          {'id':str(uuid4()),'role':'assistant','content':'','status':'pending'}]}
        chat,_=self.server.vault.save(chat)
        body={'chat_id':chat['id'],'answer_id':chat['messages'][-1]['id'],'revision':chat['revision']}
        return self.manager.create(body),body
    def wait(self,run):
        end=time.monotonic()+5
        while time.monotonic()<end:
            latest=self.manager.store.get(run['id'])
            if latest['status'] in TERMINAL and run['chat_id'] not in self.server.active_chats:return latest
            time.sleep(.02)
        self.fail('Run did not settle')
    def test_multiple_tool_rounds_persist_and_account(self):
        run,body=self.create('twice'); final=self.wait(run)
        self.assertEqual(final['status'],'completed')
        self.assertEqual(final['content'],'완료')
        self.assertEqual(len(self.receipts),3)
        self.assertEqual(self.manager.store.public(run['id'])['usage']['total_tokens'],15)
        chat=self.server.vault.get(run['chat_id'])
        self.assertEqual(chat['messages'][-1]['status'],'complete')
        self.assertEqual(chat['messages'][-1]['reasoning_effort'],'xhigh')
        duplicate=self.manager.create(body)
        self.assertEqual(duplicate['id'],run['id'])
        self.assertNotIn('history',duplicate)
        self.assertNotIn('opaque',json.dumps(self.manager.store.events(run['id'])))
    def test_busy_chat_does_not_block_another_and_cancel_is_scoped(self):
        held,_=self.create('hold'); self.assertTrue(self.transport.entered.wait(2))
        other,_=self.create('fast'); self.assertEqual(self.wait(other)['status'],'completed')
        self.manager.cancel(held['id'])
        self.assertEqual(self.wait(held)['status'],'cancelled')
        self.assertEqual(self.manager.store.get(other['id'])['status'],'completed')

    def test_queued_cancel_does_not_wait_for_busy_workers(self):
        held=[self.create('hold')[0] for _ in range(3)];end=time.monotonic()+3
        while time.monotonic()<end and sum(self.manager.store.get(r['id'])['status']=='running' for r in held)<3:time.sleep(.02)
        queued,_=self.create('fast');self.assertEqual(self.manager.store.get(queued['id'])['status'],'queued')
        self.assertEqual(self.manager.cancel(queued['id'])['status'],'cancelled')
        self.assertNotIn(queued['chat_id'],self.server.active_chats)
        self.assertEqual(self.manager.store.public(queued['id'])['usage']['total_tokens'],0)

    def test_edited_visible_history_does_not_reuse_old_tool_context(self):
        first,_=self.create('twice');self.wait(first);chat=self.server.vault.get(first['chat_id'])
        def append_turn(chat):
            chat['messages'].extend([{'id':str(uuid4()),'role':'user','content':'next','status':'complete'},
                                     {'id':str(uuid4()),'role':'assistant','content':'','status':'pending'}])
            chat,_=self.server.vault.save(chat)
            run=self.manager.create({'chat_id':chat['id'],'answer_id':chat['messages'][-1]['id'],'revision':chat['revision']});return self.wait(run)
        continued=append_turn(chat)
        self.assertTrue(any(item.get('type')=='function_call_output' for item in continued['history']))
        chat=self.server.vault.get(first['chat_id']);chat['messages'][0]['content']='changed source with same ID'
        changed=append_turn(chat)
        self.assertEqual(changed['history'][0]['content'],'changed source with same ID')
        self.assertFalse(any(item.get('type')=='function_call_output' for item in changed['history']))

    def test_round_budget_resume_keeps_completed_tool_results(self):
        chat={'id':str(uuid4()),'title':'twice','revision':0,'shared':True,'concepts':[],'model':'gpt-6.1-sol','reasoning_effort':'xhigh',
            'messages':[{'id':str(uuid4()),'role':'user','content':'twice','status':'complete'},{'id':str(uuid4()),'role':'assistant','content':'','status':'pending'}]}
        chat,_=self.server.vault.save(chat)
        config={'model':chat['model'],'reasoning_effort':chat['reasoning_effort'],'max_output_tokens':2000,'max_steps':2,'prompt':'twice','source_message_id':chat['messages'][0]['id']}
        run,_=self.manager.store.create(chat['id'],chat['messages'][-1]['id'],str(uuid4()),config,[{'role':'user','content':'twice'}])
        self.manager.execute(run['id']);self.assertEqual(self.manager.store.get(run['id'])['status'],'budget_exhausted')
        chat=self.server.vault.get(chat['id']);body={'revision':chat['revision'],'request_id':str(uuid4())}
        resumed=self.manager.resume(run['id'],body);finished=self.wait(resumed)
        self.assertEqual(finished['status'],'completed');self.assertEqual(len([i for i in finished['history'] if i.get('type')=='function_call_output']),2)
        self.assertEqual(self.manager.resume(run['id'],body)['id'],resumed['id'])


if __name__=='__main__': unittest.main()
