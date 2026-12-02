"""Long jobs cross checkpoints without repeating tools; explicit caps still pause."""
import json
import os
from pathlib import Path
import sys
import tempfile
import threading
from types import SimpleNamespace
import unittest
from uuid import uuid4

sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from agent.runner import EmptyRouter,RunManager
from agent.store import RunStore,encode
from agent.workspaces import Workspaces
from config import Settings
from knowledge import KnowledgeVault
from provider import APIError


class RoundTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory(dir=os.environ.get('GPT_TEST_TMP'))
        self.root=Path(self.temp.name);self.executed=[];self.target=5;self.requests=0;self.cancel_at=None
        self.server=SimpleNamespace(vault=KnowledgeVault(self.root),settings=Settings(self.root),store=None,
            state_lock=threading.RLock(),active_chats=set(),usage=SimpleNamespace(record=lambda *a:None))
        parent=self
        class Router(EmptyRouter):
            def execute(self,name,args,run,cancelled):
                parent.executed.append(args['value'])
                if args['value']==parent.cancel_at:parent.manager.signals[run['id']].set()
                return {'value':args['value']}
            def run_config(self,project_id):
                return {'max_steps':2,'auto_continue':True,'max_total_steps':10}
        self.manager=RunManager(self.server,self.root,SimpleNamespace(generate=self.generate),Router(),workers=0)
    def tearDown(self):self.manager.close();self.temp.cleanup()
    def generate(self,history,config,tools,instructions,on_delta,cancelled,set_upstream,purpose='tool_loop'):
        self.requests+=1
        index=sum(item.get('type')=='function_call_output' for item in history)
        if index<self.target:
            item={'type':'function_call','call_id':'call-'+str(index),'name':'echo','arguments':json.dumps({'value':index})}
            items=[item];calls=[item];text=''
        else:
            text='완료';items=[{'type':'message','role':'assistant','content':[{'type':'output_text','text':text}]}];calls=[]
        return {'id':'round-'+str(uuid4()),'model':config['model'],'items':items,'calls':calls,'text':text,
                'usage':{'input_tokens':2,'output_tokens':3,'total_tokens':5}}
    def create(self,**overrides):
        chat={'id':str(uuid4()),'title':'round regression','revision':0,'shared':False,'concepts':[],
              'model':'gpt-6.1-sol','reasoning_effort':'xhigh',
              'messages':[{'id':str(uuid4()),'role':'user','content':'long work','status':'complete'},
                          {'id':str(uuid4()),'role':'assistant','content':'','status':'pending'}]}
        chat,_=self.server.vault.save(chat)
        config={'model':chat['model'],'reasoning_effort':chat['reasoning_effort'],'max_output_tokens':2000,
                'max_steps':40,'auto_continue':True,'max_total_steps':200,**overrides}
        run,_=self.manager.store.create(chat['id'],chat['messages'][-1]['id'],str(uuid4()),config,
                                       [{'role':'user','content':'long work'}])
        self.manager.signals[run['id']]=threading.Event()
        return run
    def execute(self,run):
        self.manager.execute(run['id']);return self.manager.store.public(run['id'])
    def checkpoints(self,run):
        return [e['data']['step'] for e in self.manager.store.events(run['id'],limit=5000) if e['type']=='run.checkpoint']

    def test_job_needing_more_than_40_rounds_finishes_without_replaying_tools(self):
        self.target=45;run=self.create();final=self.execute(run)
        self.assertEqual(final['status'],'completed',final['note'])
        self.assertEqual(final['step'],46);self.assertEqual(self.requests,46)
        self.assertEqual(self.executed,list(range(45)))
        self.assertEqual(self.checkpoints(run),[40])
        self.assertEqual(final['usage']['total_tokens'],46*5)
        with self.manager.store.connect() as db:
            count,unique=db.execute('SELECT count(*),count(DISTINCT call_id) FROM tool_calls WHERE run_id=?',(run['id'],)).fetchone()
        self.assertEqual((count,unique),(45,45))

    def test_total_cap_pauses_after_saved_outputs_and_keeps_resume_available(self):
        run=self.create(max_steps=2,max_total_steps=3);final=self.execute(run)
        self.assertEqual(final['status'],'budget_exhausted')
        self.assertEqual(self.requests,3);self.assertEqual(self.executed,[0,1,2])
        self.assertEqual(self.checkpoints(run),[2]);self.assertIn('전체 3회',final['note'])
        self.assertEqual(self.server.vault.get(run['chat_id'])['messages'][-1]['status'],'interrupted')
        stored=self.manager.store.get(run['id'])
        self.assertEqual(sum(i.get('type')=='function_call_output' for i in stored['history']),3)

    def test_disabling_automatic_continuation_honors_the_original_small_limit(self):
        run=self.create(max_steps=2,auto_continue=False);final=self.execute(run)
        self.assertEqual(final['status'],'budget_exhausted');self.assertEqual(final['step'],2)
        self.assertEqual(self.requests,2);self.assertFalse(self.checkpoints(run))

    def test_cancellation_at_a_checkpoint_stops_before_another_paid_round(self):
        self.cancel_at=1;run=self.create(max_steps=2);final=self.execute(run)
        self.assertEqual(final['status'],'cancelled')
        self.assertEqual(self.executed,[0,1]);self.assertEqual(self.requests,2)

    def test_resume_uses_saved_results_and_current_continuation_settings(self):
        self.target=4;run=self.create(max_steps=1,auto_continue=False)
        self.assertEqual(self.execute(run)['status'],'budget_exhausted')
        chat=self.server.vault.get(run['chat_id'])
        resumed=self.manager.resume(run['id'],{'revision':chat['revision'],'request_id':str(uuid4())})
        final=self.execute(resumed)
        self.assertEqual(final['status'],'completed',final['note'])
        self.assertEqual(self.executed,[0,1,2,3])
        self.assertEqual(self.manager.store.get(run['id'])['status'],'budget_exhausted')
        self.assertEqual(self.manager.store.get(resumed['id'])['config']['max_total_steps'],10)


class RoundSettingsTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory(dir=os.environ.get('GPT_TEST_TMP'));root=Path(self.temp.name)
        self.store=RunStore(root/'data');self.projects=Workspaces(self.store,root/'data',root/'app')
        self.project=self.projects.create('round settings')
    def tearDown(self):self.temp.cleanup()
    def test_legacy_project_gains_defaults_without_rewriting_stored_settings(self):
        config=dict(self.project['config']);config.pop('auto_continue');config.pop('max_total_steps')
        with self.store.connect() as db:db.execute('UPDATE projects SET config=? WHERE id=?',(encode(config),self.project['id']))
        current=self.projects.get(self.project['id'])['config']
        self.assertTrue(current['auto_continue']);self.assertEqual(current['max_total_steps'],200)
        self.assertEqual(current['max_steps'],40)
        self.assertTrue(self.projects.all()[0]['config']['auto_continue'])
        with self.store.connect() as db:raw=db.execute('SELECT config FROM projects WHERE id=?',(self.project['id'],)).fetchone()[0]
        self.assertEqual(raw,encode(config))
    def test_configured_limits_and_manual_mode_are_validated_and_persisted(self):
        config=self.projects.configure(self.project['id'],{'auto_continue':False,'max_steps':2,'max_total_steps':7})['config']
        self.assertFalse(config['auto_continue']);self.assertEqual(config['max_total_steps'],7)
        for invalid in ({'auto_continue':1},{'max_total_steps':0},{'max_total_steps':1001}):
            with self.subTest(invalid=invalid),self.assertRaises(APIError):
                self.projects.configure(self.project['id'],invalid)
        self.assertEqual(self.projects.get(self.project['id'])['config']['max_total_steps'],7)


if __name__=='__main__':unittest.main()
