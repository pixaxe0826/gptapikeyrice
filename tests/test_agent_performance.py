"""Performance changes preserve tool results, sequencing, cancellation and model settings."""
from copy import deepcopy
import json
import os
from pathlib import Path
import sys
import tempfile
import threading
import time
from types import SimpleNamespace as NS
import unittest
from unittest.mock import patch
from uuid import uuid4

sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from agent.replay import model_result
from agent.transport import ResponsesTransport
from agent.runner import RunManager,EmptyRouter
from agent.store import RunStore,encode
from agent.processes import Processes
from agent.files import Files
from agent.workspaces import Workspaces
from config import Settings
from knowledge import KnowledgeVault
from provider import APIError
from test_agent import wire


class ReplayTests(unittest.TestCase):
    def test_transport_allows_batches_without_changing_quality_settings(self):
        config={'model':'gpt-6.1-sol','reasoning_effort':'xhigh','max_output_tokens':128000}
        transport=ResponsesTransport(NS(load=lambda:'offline-dummy-key'))
        with patch('agent.transport.request.build_opener') as build:
            build.return_value.open.return_value=wire([{'type':'message','role':'assistant','content':[{'type':'output_text','text':'done'}]}])
            transport.generate([{'role':'user','content':'q'}],config,[{'type':'function','name':'echo'}],
                               'instructions',lambda _:None,lambda:False,lambda _:None)
            payload=json.loads(build.return_value.open.call_args.args[0].data)
        self.assertTrue(payload['parallel_tool_calls'])
        self.assertEqual(payload['model'],config['model'])
        self.assertEqual(payload['reasoning']['effort'],'xhigh')
        self.assertEqual(payload['max_output_tokens'],128000);self.assertFalse(payload['store'])

    def test_stateless_replay_preserves_opaque_reasoning_and_stable_chat_key(self):
        transport = ResponsesTransport(NS(load=lambda:'offline-dummy-key'))
        history = [
            {'role':'user','content':'q'},
            {'type':'reasoning','id':'rs_old','summary':[]},
            {'type':'reasoning','id':'rs_new','summary':[], 'encrypted_content':'opaque'},
            {'type':'function_call_output','call_id':'call_a','output':'ok'},
        ]
        config = {'model':'gpt-6.1-sol', 'reasoning_effort':'xhigh', 'max_output_tokens':16384}
        payloads = []
        with patch('agent.transport.request.build_opener') as build:
            for chat_id in ('chat-one', 'chat-one', 'chat-two'):
                build.return_value.open.return_value = wire([
                    {'type':'message','role':'assistant','content':[{'type':'output_text','text':'done'}]},
                ])
                transport.generate(history, dict(config, chat_id=chat_id), [], 'base',
                                   lambda _:None, lambda:False, lambda _:None)
                payloads.append(json.loads(build.return_value.open.call_args.args[0].data))
        first, second, other = payloads
        self.assertEqual(first['include'], ['reasoning.encrypted_content'])
        self.assertEqual(first['input'], [history[0], *history[2:]])
        self.assertEqual(first['prompt_cache_key'], second['prompt_cache_key'])
        self.assertNotEqual(first['prompt_cache_key'], other['prompt_cache_key'])
        self.assertFalse(first['store'])

    def test_only_self_contained_echoes_are_removed_and_original_receipt_is_unchanged(self):
        args={'content':'print("hello")\n','expected_hash':None}
        receipt={'path':'new.py','change_id':'change','diff':'+print("hello")\n','content_hash':'hash','truncated':False}
        original=deepcopy(receipt);out=model_result('write_file',args,receipt,'call-new')
        self.assertEqual(receipt,original);self.assertNotIn('diff',out)
        self.assertEqual(out['diff_source']['call_id'],'call-new')
        edited=model_result('write_file',dict(args,expected_hash='old'),receipt,'call-edit')
        self.assertEqual(edited['diff'],receipt['diff'])
        command={'argv':['python','-c','CODE'*5000],'stdout':'actual log','stderr':'','exit_code':0}
        before=deepcopy(command);projected=model_result('run_command',{'argv':command['argv']},command,'call-cmd')
        self.assertEqual(command,before);self.assertEqual(projected['stdout'],'actual log')
        self.assertEqual(projected['argv_source']['call_id'],'call-cmd')
        self.assertLess(len(encode(projected)),len(encode(command))//10)
        self.assertEqual(model_result('poll_command',{},command,'poll')['argv'],command['argv'])
        self.assertIn('argv',model_result('run_command',{'argv':['DIFFERENT']},command,'other'))

    def test_batch_runs_in_order_and_full_receipts_remain_in_journal(self):
        with tempfile.TemporaryDirectory(dir=os.environ.get('GPT_TEST_TMP')) as temp:
            root=Path(temp);server=NS(vault=KnowledgeVault(root),settings=Settings(root),store=None,
                state_lock=threading.RLock(),active_chats=set(),usage=NS(record=lambda *args:None))
            observed=[];snapshots=[]
            class Router(EmptyRouter):
                def execute(self,name,args,run,cancelled):
                    observed.append(args['path'])
                    return {'path':args['path'],'change_id':args['path'],'diff':'FULL_DIFF_'+args['content'],'content_hash':'hash'}
            def generate(history,config,*args,**kwargs):
                snapshots.append(deepcopy(history))
                if len(snapshots)==1:
                    calls=[{'type':'function_call','call_id':str(i),'name':'write_file',
                            'arguments':json.dumps({'path':str(i),'content':'source-'+str(i),'expected_hash':None})} for i in range(2)]
                    return {'id':str(uuid4()),'model':config['model'],'items':calls,'calls':calls,'text':'','usage':{}}
                outputs=[x for x in history if x.get('type')=='function_call_output']
                self.assertEqual([x['call_id'] for x in outputs],['0','1'])
                return {'id':str(uuid4()),'model':config['model'],'items':[],'calls':[],'text':'done','usage':{}}
            manager=RunManager(server,root,NS(generate=generate),Router())
            try:
                config={'model':'gpt-6.1-sol','reasoning_effort':'xhigh','max_output_tokens':128000,'max_steps':3}
                run,_=manager.store.create('chat','answer',str(uuid4()),config,[{'role':'user','content':'batch'}])
                manager.execute(run['id'])
                final=manager.store.get(run['id']);self.assertEqual(final['status'],'completed')
                self.assertEqual(observed,['0','1']);self.assertEqual(len(snapshots),2)
                with manager.store.connect() as db:
                    receipts=[json.loads(r[0]) for r in db.execute('SELECT result FROM tool_calls ORDER BY call_id')]
                self.assertTrue(all(r['diff'].startswith('FULL_DIFF_') for r in receipts))
                self.assertTrue(all('diff_source' in json.loads(r['output']) for r in final['history'] if r.get('type')=='function_call_output'))
            finally:manager.close()


class CommandWaitTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory(dir=os.environ.get('GPT_TEST_TMP'));self.base=Path(self.temp.name)
        store=RunStore(self.base/'data');projects=Workspaces(store,self.base/'data',self.base/'app')
        self.project=projects.create('wait regression');self.processes=Processes(store,Files(store,projects))
    def tearDown(self):self.processes.close();self.temp.cleanup()
    def start(self,script,**kwargs):return self.processes.start(self.project['id'],'run',[sys.executable,'-c',script],**kwargs)

    def test_command_longer_than_two_seconds_returns_complete_without_poll_round(self):
        result=self.start('import time;time.sleep(2.3);print("ALL_CHECKS_PASSED")')
        self.assertTrue(result['finished']);self.assertEqual(result['exit_code'],0)
        self.assertIn('ALL_CHECKS_PASSED',result['stdout'])

    def test_background_and_bounded_foreground_still_return_promptly(self):
        start=time.monotonic();command=self.start('import time;time.sleep(.5)',background=True)
        self.assertLess(time.monotonic()-start,1);self.assertFalse(command['finished'])
        result=self.processes.poll(command['id'],20)
        self.assertTrue(result['finished'])
        start=time.monotonic();self.assertTrue(self.processes.poll(command['id'],60)['finished'])
        self.assertLess(time.monotonic()-start,.2)
        with self.assertRaises(APIError):self.processes.poll(command['id'],61)
        with patch('agent.processes.FOREGROUND_WAIT_SECONDS',.05):
            command=self.start('import time;time.sleep(.4)')
        self.assertFalse(command['finished']);self.assertTrue(self.processes.poll(command['id'],1)['finished'])

    def test_cancel_interrupts_foreground_wait_without_touching_other_command(self):
        answer=[];thread=threading.Thread(target=lambda:answer.append(self.start('import time;time.sleep(30)')))
        thread.start();end=time.monotonic()+3
        while not self.processes.owned and time.monotonic()<end:time.sleep(.01)
        start=time.monotonic();self.processes.cancel_run('run');thread.join(2)
        self.assertFalse(thread.is_alive());self.assertLess(time.monotonic()-start,2)
        self.assertEqual(answer[0]['status'],'cancelled')
        other=self.processes.start(self.project['id'],'other',[sys.executable,'-c','print("OTHER_OK")'])
        self.assertEqual(other['exit_code'],0);self.assertIn('OTHER_OK',other['stdout'])

    @unittest.skipUnless(os.name=='nt','Windows batch boundary')
    def test_batch_escape_guard_rejects_metacharacters_and_line_breaks(self):
        script=Path(self.project['root'])/'echo args.cmd';script.write_text('@echo off\r\necho %~1\r\n',encoding='ascii')
        for value in ('x&echo bad','x|echo bad','%PATH%','!var!','"quoted"','x\ry','x\ny','(x)','x^y','x>y','x<y'):
            with self.subTest(value=value),self.assertRaises(APIError):
                self.processes.start(self.project['id'],'run',[str(script),value])
        result=self.processes.start(self.project['id'],'run',[str(script),'normal argument'])
        self.assertEqual(result['exit_code'],0);self.assertIn('normal argument',result['stdout'])


if __name__=='__main__':unittest.main()
