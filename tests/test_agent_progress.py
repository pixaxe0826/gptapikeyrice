"""Observable progress, durable replay, honest command states and no extra inference."""
import os
from pathlib import Path
import sys
import tempfile
import threading
from types import SimpleNamespace
import unittest
from uuid import uuid4

sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from agent.progress import Progress,activity
from agent.runner import EmptyRouter,RunManager
from agent.store import RunStore
from config import Settings
from knowledge import KnowledgeVault


class ProgressTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory(dir=os.environ.get('GPT_TEST_TMP'))
        self.store=RunStore(Path(self.temp.name));self.clock=[0]
        self.progress=Progress(self.store,clock=lambda:self.clock[0])
        self.run,_=self.store.create('chat','answer','request',
            {'model':'gpt-6.1-sol','reasoning_effort':'xhigh'},[])
        self.store.transition(self.run['id'],'running')
    def tearDown(self):self.temp.cleanup()
    def reports(self):return self.store.public(self.run['id'])['progress']

    def test_wait_report_is_throttled_durable_and_stops_after_settlement(self):
        self.progress.report(self.run['id'],'model','모델 응답 대기 중')
        self.clock[0]=29;self.progress.tick();self.assertEqual(len(self.reports()),1)
        self.clock[0]=31;self.progress.tick();reports=self.reports()
        self.assertEqual(reports[-1]['kind'],'waiting')
        self.assertEqual(reports[-1]['elapsed_seconds'],31)
        reopened=RunStore(Path(self.temp.name))
        self.assertEqual(reopened.public(self.run['id'])['progress'],reports)
        self.store.transition(self.run['id'],'completed')
        self.clock[0]=62;self.progress.tick()
        self.assertEqual(self.reports(),reports)
        self.assertNotIn(self.run['id'],self.progress.active)

    def test_approval_is_visible_immediately_and_during_long_wait(self):
        self.progress.report(self.run['id'],'tool','명령 실행 중')
        self.store.transition(self.run['id'],'waiting_approval','run_command')
        self.assertEqual(self.reports()[-1]['text'],'승인 대기 중')
        self.clock[0]=31;self.progress.tick()
        self.assertEqual(self.reports()[-1]['phase'],'approval')
        self.assertEqual(self.reports()[-1]['text'],'승인 대기 중')

    def test_background_command_is_never_reported_as_finished(self):
        phase,text=activity('run_command',{},'succeeded',{'status':'running','exit_code':None})
        self.assertEqual(phase,'command');self.assertNotIn('완료',text)
        phase,text=activity('run_command',{},'failed',{'status':'failed','exit_code':1})
        self.assertEqual(phase,'error');self.assertIn('종료 코드 1',text)
        self.assertNotIn('PASS',text)

    def test_reports_are_bounded_redacted_and_do_not_expose_raw_items(self):
        for index in range(45):
            self.store.event(self.run['id'],'assistant.commentary',{'text':str(index)+' sk-proj-'+'S'*30})
        self.store.event(self.run['id'],'tool.result',{'encrypted_content':'NEVER_PUBLIC','result':'RAW_TOOL_DATA'})
        public=self.store.public(self.run['id'])
        self.assertEqual(len(public['progress']),40)
        self.assertTrue(all('S'*30 not in value['text'] for value in public['progress']))
        self.assertNotIn('NEVER_PUBLIC',str(public));self.assertNotIn('RAW_TOOL_DATA',str(public))
        self.assertEqual([r['seq'] for r in public['progress']],sorted(r['seq'] for r in public['progress']))

    def test_report_and_stop_are_scoped_to_one_chat(self):
        second,_=self.store.create('other','answer2','request2',
            {'model':'gpt-6.1-sol','reasoning_effort':'xhigh'},[])
        self.progress.report(self.run['id'],'tool','first chat')
        self.progress.report(second['id'],'model','second chat')
        self.progress.forget(self.run['id'])
        self.clock[0]=31;self.progress.tick()
        self.assertEqual(len(self.reports()),1)
        self.assertEqual(self.store.public(second['id'])['progress'][-1]['text'],'second chat')


class RunnerProgressTests(unittest.TestCase):
    def test_default_updates_and_heartbeat_use_only_existing_model_rounds(self):
        with tempfile.TemporaryDirectory(dir=os.environ.get('GPT_TEST_TMP')) as directory:
            root=Path(directory);calls=[];clock=[0]
            server=SimpleNamespace(vault=KnowledgeVault(root),settings=Settings(root),store=None,
                state_lock=threading.RLock(),active_chats=set(),usage=SimpleNamespace(record=lambda *a:None))
            class Router(EmptyRouter):
                def execute(self,*args):return {'status':'completed','exit_code':0}
            def generate(history,config,tools,instructions,on_delta,cancelled,set_upstream,purpose='tool_loop'):
                calls.append(purpose)
                self.assertIn('progress',instructions)
                if len(calls)==1:
                    clock[0]=31;manager.progress.tick()
                    text='파일을 확인했습니다. 다음으로 실행 결과를 검증하겠습니다.'
                    call={'type':'function_call','call_id':'c','name':'run_command','arguments':'{}'}
                    items=[{'type':'message','role':'assistant','content':[{'type':'output_text','text':text}]},call]
                    tool_calls=[call]
                else:
                    text='완료';items=[{'type':'message','role':'assistant','content':[{'type':'output_text','text':text}]}];tool_calls=[]
                return {'id':str(uuid4()),'model':config['model'],'text':text,'items':items,'calls':tool_calls,
                        'usage':{'input_tokens':2,'output_tokens':3,'total_tokens':5}}
            manager=RunManager(server,root,SimpleNamespace(generate=generate),Router(),workers=0)
            manager.progress.clock=lambda:clock[0]
            try:
                chat={'id':str(uuid4()),'title':'progress','revision':0,'shared':False,'concepts':[],
                      'model':'gpt-6.1-sol','reasoning_effort':'xhigh',
                      'messages':[{'id':str(uuid4()),'role':'user','content':'work','status':'complete'},
                                  {'id':str(uuid4()),'role':'assistant','content':'','status':'pending'}]}
                chat,_=server.vault.save(chat)
                config={'model':'gpt-6.1-sol','reasoning_effort':'xhigh','max_output_tokens':2000,'max_steps':3}
                run,_=manager.store.create(chat['id'],chat['messages'][-1]['id'],str(uuid4()),config,[{'role':'user','content':'work'}])
                manager.execute(run['id']);final=manager.store.public(run['id'])
                self.assertEqual(final['status'],'completed',final['note'])
                self.assertEqual(calls,['tool_loop','tool_loop'])
                self.assertEqual(final['usage']['total_tokens'],10)
                self.assertTrue(any(r['kind']=='waiting' for r in final['progress']))
                self.assertTrue(any(r['kind']=='message' and '다음으로 실행 결과를 검증' in r['text'] for r in final['progress']))
                self.assertTrue(any('종료 코드 0' in r['text'] for r in final['progress']))
                self.assertNotIn(run['id'],manager.progress.active)
            finally:manager.close()


if __name__=='__main__':unittest.main()
