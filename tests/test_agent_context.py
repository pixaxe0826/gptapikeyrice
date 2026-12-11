"""Regressions for oversized current turns and Responses replay boundaries."""
from copy import deepcopy
import base64
import os
from pathlib import Path
import sys
import tempfile
import threading
from types import SimpleNamespace
import unittest
from uuid import uuid4

sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from agent.context import compact,context_size
from agent.store import encode
from provider import APIError


def round_items(index,size=5000):
    return [
        {'type':'reasoning','id':'rs_'+str(index),'encrypted_content':'opaque_'+str(index)},
        {'type':'function_call','call_id':str(index),'name':'read_file','arguments':'{}'},
        {'type':'function_call_output','call_id':str(index),'output':'x'*size},
    ]


class ContextTests(unittest.TestCase):
    def setUp(self):
        self.run={'id':'test','project_id':'project','config':{
            'context_chars':18000,'max_output_tokens':128000,
            'model':'gpt-6.1-sol','reasoning_effort':'xhigh'}}
        self.requests=[]; self.events=[]; self.updates=[]; self.receipts=[]
        def generate(run,history,config,tools,instructions,**kwargs):
            self.requests.append(deepcopy((history,config,tools,instructions,kwargs)))
            return {'id':'summary','text':'Goal: fix failing test; original files and pending work remain.'}
        self.manager=SimpleNamespace(generate=generate,
            record_aux=lambda *args:self.receipts.append(args),
            store=SimpleNamespace(event=lambda *args:self.events.append(args),
                                  update=lambda *args,**kwargs:self.updates.append((args,kwargs))))
        self.processes=SimpleNamespace(list=lambda _:[{
            'id':'cmd-1','argv':['python','build.py'],'cwd':'project','status':'running'}])

    def history(self):
        # The old code selected this second user turn, retaining >18k and failing
        # even though multiple completed tool rounds could safely be summarized.
        history=[{'role':'user','content':'old goal'},
                 {'role':'assistant','content':'previous answer'},
                 {'role':'user','content':'Current goal: fix failing test.'}]
        for index in range(6):history.extend(round_items(index))
        return history

    def assert_pairs(self,history,pending=()):
        calls=set()
        for item in history:
            if item.get('type')=='function_call':calls.add(item['call_id'])
            elif item.get('type')=='function_call_output':
                self.assertIn(item['call_id'],calls);calls.remove(item['call_id'])
        self.assertEqual(calls,set(pending))

    def test_oversized_nonfirst_user_turn_compacts_inside_completed_rounds(self):
        history=self.history();original=deepcopy(history)
        result=compact(history,self.run,self.manager,self.processes)
        self.assertLess(len(encode(result)),self.run['config']['context_chars'])
        self.assertEqual(history,original)
        self.assert_pairs(result)
        self.assertEqual(result[-3:],history[-3:])
        self.assertIn('Current goal: fix failing test.',self.requests[0][0][0]['content'])
        self.assertNotIn('encrypted_content',self.requests[0][0][0]['content'])
        self.assertIn('cmd-1',result[0]['content'])
        self.assertEqual(len(self.receipts),1)
        self.assertEqual(self.events[0][1],'context.compacted')
        self.assertEqual(self.requests[0][1]['model'],self.run['config']['model'])
        self.assertEqual(self.requests[0][1]['reasoning_effort'],'xhigh')

    def test_compaction_preserves_run_context_before_appending_summary(self):
        from agent.context import COMPACTION_HEADING, with_run_context
        history = with_run_context(self.history(), 'Fixed project context')
        result = compact(history, self.run, self.manager, self.processes)
        self.assertEqual(result[0], history[0])
        self.assertTrue(result[1]['content'].startswith(COMPACTION_HEADING))
        self.assertLess(context_size(result), context_size(history))

    def test_pending_call_and_its_reasoning_are_not_removed_or_reexecuted(self):
        history=self.history()+round_items('pending',1000)[:2]
        result=compact(history,self.run,self.manager,self.processes)
        self.assert_pairs(result,{'pending'})
        self.assertEqual(result[-2:],history[-2:])
        self.assertNotIn('opaque_pending',self.requests[0][0][0]['content'])

    def test_batch_of_calls_is_never_split_between_outputs(self):
        history=self.history()+[
            {'type':'reasoning','encrypted_content':'batch-reasoning'},
            {'type':'function_call','call_id':'a','name':'read_file','arguments':'{}'},
            {'type':'function_call','call_id':'b','name':'read_file','arguments':'{}'},
            {'type':'function_call_output','call_id':'a','output':'a'*7000},
            {'type':'function_call_output','call_id':'b','output':'b'*2000},
            {'role':'assistant','content':'latest observation'},
        ]
        result=compact(history,self.run,self.manager,self.processes)
        self.assert_pairs(result)
        retained={item.get('call_id') for item in result}
        self.assertEqual('a' in retained,'b' in retained)
        self.assertEqual(result[-1],history[-1])

    def test_compacts_again_after_more_rounds_without_accumulating_summaries(self):
        history=self.history()
        for cycle in range(3):
            history=compact(history,self.run,self.manager,self.processes)
            self.assertLessEqual(len(encode(history)),18000)
            self.assert_pairs(history)
            self.assertEqual(sum('Earlier task state (' in item.get('content','')
                                 for item in history if isinstance(item.get('content'),str)),1)
            for index in range(6):history.extend(round_items(str(cycle)+'-'+str(index)))
        self.assertEqual(len(self.requests),3)

    def test_small_history_does_not_make_a_paid_summary_request(self):
        history=[{'role':'user','content':'small input'}]
        self.assertIs(compact(history,self.run,self.manager,self.processes),history)
        self.assertFalse(self.requests);self.assertFalse(self.updates)

    def test_large_base64_screenshot_does_not_overflow_text_budget_or_lose_pixels(self):
        import struct
        # A valid PNG header with an intentionally large wire payload.
        pixels=b'\x89PNG\r\n\x1a\n'+b'\0\0\0\rIHDR'+struct.pack('>II',1280,900)+b'x'*190000
        url='data:image/png;base64,'+base64.b64encode(pixels).decode()
        history=[{'role':'user','content':'x'*120000},
            {'role':'user','content':[{'type':'input_image','image_url':url,'detail':'auto'}]}]
        self.run['config']['context_chars']=180000
        self.assertGreater(len(encode(history)),180000);self.assertLess(context_size(history),180000)
        result=compact(history,self.run,self.manager,self.processes)
        self.assertIs(result,history);self.assertEqual(result[-1]['content'][0]['image_url'],url)
        self.assertFalse(self.requests)

    def test_invalid_image_data_does_not_bypass_text_budget(self):
        history=[{'role':'user','content':[{'type':'input_image','image_url':'data:image/png;base64,'+'x'*50000}]}]
        self.assertEqual(context_size(history),len(encode(history)))
        with self.assertRaises(APIError):compact(history,self.run,self.manager,self.processes)

    def test_single_large_input_is_not_silently_dropped(self):
        history=[{'role':'user','content':'x'*50000}]
        with self.assertRaises(APIError):compact(history,self.run,self.manager,self.processes)
        self.assertFalse(self.requests);self.assertFalse(self.updates)
        self.assertEqual(len(history[0]['content']),50000)

    def test_summary_and_long_command_metadata_also_fit_the_budget(self):
        self.manager.generate=lambda *args,**kwargs:{'id':'summary','text':'summary\n'*5000}
        self.processes=SimpleNamespace(list=lambda _:[{
            'id':'long-command','argv':['python','x'*3500],'cwd':'project','status':'running'}])
        result=compact(self.history(),self.run,self.manager,self.processes)
        self.assertLessEqual(len(encode(result)),18000)
        self.assertIn('long-command',result[0]['content'])
        self.assert_pairs(result)

    def test_runner_reaches_completed_and_accounts_for_summary_separately(self):
        from agent.runner import EmptyRouter, RunManager
        from config import Settings
        from knowledge import KnowledgeVault

        class Router(EmptyRouter):
            def compact(router,history,run,manager):
                return compact(history,run,manager,self.processes)

        purposes=[]
        def generate(history,config,tools,instructions,on_delta,cancelled,set_upstream,purpose='tool_loop'):
            purposes.append(purpose)
            if purpose=='tool_loop':
                self.assertLessEqual(len(encode(history)),18000)
                self.assert_pairs(history)
            text='Goal fix failing test; continue with retained latest results.' if purpose=='compaction' else '완료'
            return {'id':'response-'+str(uuid4()),'model':config['model'],'text':text,'calls':[],
                    'items':[{'type':'message','role':'assistant','content':[{'type':'output_text','text':text}]}],
                    'usage':{'input_tokens':2,'output_tokens':3,'total_tokens':5}}

        with tempfile.TemporaryDirectory(dir=os.environ.get('GPT_TEST_TMP')) as directory:
            root=Path(directory);receipts=[]
            server=SimpleNamespace(vault=KnowledgeVault(root),settings=Settings(root),store=None,
                state_lock=threading.RLock(),active_chats=set(),
                usage=SimpleNamespace(record=lambda *args:receipts.append(args)))
            manager=RunManager(server,root,SimpleNamespace(generate=generate),Router())
            try:
                chat={'id':str(uuid4()),'title':'context regression','revision':0,'shared':False,'concepts':[],
                    'model':'gpt-6.1-sol','reasoning_effort':'xhigh',
                    'messages':[{'id':str(uuid4()),'role':'user','content':'fix failing test','status':'complete'},
                                {'id':str(uuid4()),'role':'assistant','content':'','status':'pending'}]}
                chat,_=server.vault.save(chat)
                config=dict(self.run['config'],max_steps=2)
                run,_=manager.store.create(chat['id'],chat['messages'][-1]['id'],str(uuid4()),config,self.history())
                manager.execute(run['id'])
                finished=manager.store.get(run['id'])
                self.assertEqual(finished['status'],'completed',finished['note'])
                self.assertEqual(finished['content'],'완료')
                self.assertEqual(server.vault.get(chat['id'])['messages'][-1]['status'],'complete')
                self.assertEqual(purposes,['compaction','tool_loop'])
                self.assertEqual(len(receipts),2)
                self.assertEqual(manager.store.public(run['id'])['usage']['total_tokens'],10)
                self.assertTrue(any(event['type']=='context.compacted'
                                    for event in manager.store.events(run['id'])))
            finally:manager.close()


if __name__=='__main__':unittest.main()
