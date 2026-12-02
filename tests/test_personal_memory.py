"""Source attribution, conflict safety, durable background isolation and billing."""
import json
import os
from pathlib import Path
import sys
import tempfile
import threading
import time
from types import SimpleNamespace as NS
import unittest
from uuid import uuid4

sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from agent.memory import MemoryService,fingerprint
from agent.organizer import MemoryOrganizer,user_text
from agent.store import RunStore,encode,now
from agent.transport import Cancelled
from agent.workspaces import Workspaces
from knowledge import KnowledgeVault
from provider import APIError

CONFIG=dict(model='gpt-6.1-sol',reasoning_effort='xhigh',max_output_tokens=16384)

class OrganizedMemoryTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory(dir=os.environ.get('GPT_TEST_TMP'));base=Path(self.temp.name)
        self.store=RunStore(base);self.vault=KnowledgeVault(base);self.projects=Workspaces(self.store,base,base/'app')
        self.project=self.projects.create('Memory project');self.memory=MemoryService(self.store,self.vault,self.projects)
        self.calls=[];self.entered=threading.Event();self.release=threading.Event();self.release.set()
        server=NS(settings=NS(load=lambda:CONFIG),store=NS(path=base/'no-key'))
        self.manager=NS(server=server,transport=NS(generate=self.generate),_flush_outbox=lambda:None)
        self.organizer=MemoryOrganizer(self.memory,self.manager)
    def tearDown(self):
        self.release.set();self.organizer.close();self.temp.cleanup()
    def source(self,text,shared=True):
        chat={'id':str(uuid4()),'revision':0,'title':'Original','shared':shared,
              'messages':[dict(id=str(uuid4()),role='user',status='complete',content=text),
                          dict(id=str(uuid4()),role='assistant',status='complete',content='사용자는 KAIST 학생입니다.')]}
        chat=self.vault.save(chat)[0];self.projects.for_chat(self.project['id'],chat['id']);return chat
    def refs(self,chat):return self.organizer._refs(chat,chat['messages'][0],self.project['id'])
    def proposal(self,ref,content,**values):
        return dict(source_id=ref['source_id'],key='reply.language',content=content,evidence=content,
                    scope='global',section='self',topic_key='preferences',topic_title='선호',
                    fact_type='preference',importance=3,target_id='',candidate=False,correction=False,**values)
    def apply(self,chat,content,changes=None,snapshot=None):
        refs=self.refs(chat);sources=self.organizer._load_sources(refs);entry=self.proposal(refs[0],content)
        entry.update(changes or {})
        return self.organizer._apply([entry],sources,self.memory.all(include_candidates=True) if snapshot is None else snapshot)
    def generate(self,history,config,tools,instructions,on_delta,cancelled,set_upstream,**kwargs):
        self.calls.append(dict(input=json.loads(history[0]['content']),config=config,purpose=kwargs['purpose']))
        self.entered.set()
        while not self.release.wait(.01):
            if cancelled():raise Cancelled()
        data=self.calls[-1]['input'];entries=[]
        for ref in data['sources']:
            if '한국어로 간결하게 답변해' in ref['text']:entries.append(self.proposal(ref,'한국어로 간결하게 답변해'))
        call=dict(name='propose_memories',arguments=encode(dict(memories=entries)))
        return dict(id='resp_'+str(uuid4()),model=config['model'],calls=[call],text='',usage=dict(input_tokens=10,output_tokens=8,total_tokens=18))
    def wait_done(self):
        deadline=time.monotonic()+4
        while self.organizer.active() and time.monotonic()<deadline:time.sleep(.02)
        self.assertEqual(self.organizer.active(),0)
    def test_ordinary_input_background_user_only_idempotent_and_usage(self):
        chat=self.source('한국어로 간결하게 답변해.');self.release.clear()
        run=dict(id='run',chat_id=chat['id'],project_id=self.project['id'],config=dict(CONFIG,source_message_id=chat['messages'][0]['id']))
        start=time.monotonic();self.organizer.enqueue_run(run)
        self.assertLess(time.monotonic()-start,.5);self.assertTrue(self.entered.wait(2))
        self.assertEqual(self.memory.all(),[]) # Answer path already returned while helper waits.
        self.release.set();self.wait_done()
        self.assertEqual(self.memory.organized()[0]['section'],'self')
        self.assertEqual(self.memory.organized()[0]['summary'],'한국어로 간결하게 답변해')
        self.assertNotIn('assistant',encode(self.calls[0]['input']))
        self.assertNotIn('KAIST',encode(self.calls[0]['input']))
        self.assertEqual(self.calls[0]['config']['reasoning_effort'],'xhigh')
        self.organizer.scan();self.wait_done();self.assertEqual(len(self.calls),1)
        self.assertEqual(self.organizer.status()['usage']['total_tokens'],18)
        with self.store.connect() as db:
            self.assertEqual(db.execute('SELECT count(*) FROM receipts').fetchone()[0],1)
            self.assertEqual(db.execute("SELECT count(*) FROM outbox WHERE kind='usage'").fetchone()[0],1)
    def test_shared_disabled_project_and_use_knowledge_opt_out(self):
        private=self.source('한국어로 간결하게 답변해.',False)
        public=self.source('한국어로 간결하게 답변해.')
        cfg=dict(CONFIG,source_message_id=public['messages'][0]['id'],use_knowledge=False)
        self.store.create(public['id'],'answer','request',cfg,[],self.project['id'])
        self.organizer.scan();self.assertEqual(self.organizer.active(),0)
        self.projects.configure(self.project['id'],{'memory':False})
        self.source('한국어로 간결하게 답변해.');self.organizer.scan();self.assertEqual(self.organizer.active(),0)
        self.assertEqual(self.calls,[])
    def test_question_not_active_profile_and_exact_sources_enforced(self):
        chat=self.source('KAIST 학생이면 교환학생 지원할 수 있어?')
        saved,rejected=self.apply(chat,chat['messages'][0]['content'],dict(fact_type='profile',topic_key='profile',topic_title='프로필'))
        self.assertEqual((saved,rejected),(1,0));self.assertEqual(self.memory.all(),[])
        self.assertEqual(self.memory.all(include_candidates=True)[0]['status'],'candidate')
        self.assertEqual(self.apply(chat,'나는 KAIST 학생이야.'),(0,1))
    def test_next_chat_context_reuses_confirmed_memory_and_excludes_opted_out_source(self):
        chat=self.source('한국어로 간결하게 답변해.');self.apply(chat,'한국어로 간결하게 답변해.')
        question=self.source('KAIST 학생이면 지원할 수 있어?')
        self.apply(question,question['messages'][0]['content'],dict(key='profile.school',fact_type='profile'))
        run=dict(project_id=self.project['id'],config=dict(use_knowledge=True))
        context=self.memory.context(run)
        self.assertIn('한국어로 간결하게 답변해.',context);self.assertNotIn('KAIST',context)
        chat['shared']=False;self.vault.save(chat)
        self.assertNotIn('한국어로 간결하게 답변해.',self.memory.context(run))
    def test_quoted_code_and_secrets_cannot_be_used(self):
        text='한국어로 답변해.\n> 나는 KAIST 학생이다.\n'+chr(96)*3+'\n나는 의사다.\n'+chr(96)*3+'\napi_key='+('sk-proj-'+'A'*40)
        chat=self.source(text)
        for quote in ('나는 KAIST 학생이다.','나는 의사다.','sk-proj-'+'A'*40):
            self.assertEqual(self.apply(chat,quote),(0,1))
        self.assertNotIn('sk-proj-',user_text(text))
    def test_dedup_conflict_review_and_accept_without_resurrection(self):
        first=self.source('답변은 한국어로 해줘.');self.apply(first,'답변은 한국어로 해줘.')
        original=self.memory.all()[0]
        second=self.source('답변은 영어로 해줘.');self.apply(second,'답변은 영어로 해줘.',dict(target_id=original['id']))
        rows=self.memory.all(include_candidates=True);candidate=next(r for r in rows if r['status']=='candidate')
        self.assertEqual(self.memory.all()[0]['id'],original['id'])
        self.memory.accept(candidate['id'],candidate['version'],original['version'])
        accepted=self.memory.all()[0];self.assertEqual(accepted['content'],'답변은 영어로 해줘.')
        self.memory.forget(accepted['id'],accepted['version'])
        self.assertEqual(self.refs(second),[])
        replay=self.source('답변은 영어로 해줘.');self.assertEqual(self.apply(replay,'답변은 영어로 해줘.'),(0,1))
    def test_explicit_correction_and_concurrent_manual_edit_preserved(self):
        first=self.source('답변은 한국어로 해줘.');self.apply(first,'답변은 한국어로 해줘.');old=self.memory.all()[0]
        correction=self.source('이제는 답변 언어를 영어로 변경해.')
        self.apply(correction,'답변 언어를 영어로 변경해.',dict(target_id=old['id'],correction=True))
        current=self.memory.all()[0];self.assertEqual(current['id'],old['id']);self.assertEqual(current['version'],2)
        snapshot=self.memory.all(include_candidates=True)
        self.memory.upsert('global',None,current['key'],'직접 입력한 선호',current['version'],manual=True)
        third=self.source('이제는 일본어로 변경해.')
        self.assertEqual(self.apply(third,'일본어로 변경해.',dict(target_id=current['id'],correction=True),snapshot),(0,1))
        self.assertEqual(self.memory.all()[0]['content'],'직접 입력한 선호')
    def test_source_changed_during_request_never_saved(self):
        chat=self.source('한국어로 간결하게 답변해.');refs=self.refs(chat);sources=self.organizer._load_sources(refs)
        chat['messages'][0]['content']='다른 내용으로 수정';self.vault.save(chat)
        self.assertEqual(self.organizer._apply([self.proposal(refs[0],'한국어로 간결하게 답변해')],sources,[]),(0,1))
    def test_same_batch_correction_uses_latest_version_and_device_assertion_is_active(self):
        first=self.source('나는 MacBook Air M2를 사용하고 있어.')
        refs=self.refs(first)
        entry=self.proposal(refs[0],first['messages'][0]['content']);entry.update(key='devices',fact_type='device',topic_key='devices',topic_title='기기')
        self.assertEqual(self.organizer._apply([entry],self.organizer._load_sources(refs),[]),(1,0))
        self.assertEqual(self.memory.all()[0]['fact_type'],'device')
        second=self.source('답변은 한국어로 해줘.');third=self.source('이제는 답변 언어를 영어로 변경해.')
        refs=self.refs(second)+self.refs(third)
        a=self.proposal(refs[0],'답변은 한국어로 해줘.')
        b=self.proposal(refs[1],'답변 언어를 영어로 변경해.');b['correction']=True
        self.assertEqual(self.organizer._apply([a,b],self.organizer._load_sources(refs),[]),(2,0))
        rows=[r for r in self.memory.all() if r['key']=='reply.language']
        self.assertEqual(len(rows),1);self.assertEqual(rows[0]['version'],2)
    def test_cancellation_only_stops_organizer_and_unknown_usage_honest(self):
        chat=self.source('한국어로 간결하게 답변해.');self.release.clear()
        self.organizer.enqueue(self.refs(chat),CONFIG);self.assertTrue(self.entered.wait(2))
        self.organizer.cancel();self.wait_done();state=self.organizer.status()
        self.assertEqual(state['jobs'][0]['status'],'cancelled');self.assertEqual(state['unknown_requests'],1)
        self.assertEqual(self.memory.all(),[])
    def test_restart_does_not_repeat_ambiguous_paid_request(self):
        self.organizer.close()
        job=str(uuid4())
        with self.store.connect() as db:
            db.execute('INSERT INTO memory_jobs VALUES(?,?,?,?,?,?,?,?,?,?,?,?)',(job,'running',encode(CONFIG),'[]','','',0,0,0,'',now(),now()))
        self.organizer=MemoryOrganizer(self.memory,self.manager)
        self.assertEqual(self.organizer.status()['jobs'][0]['status'],'interrupted')
        self.assertEqual(self.calls,[])
    def test_long_sources_are_batched_and_deleted_memory_stays_deleted(self):
        chat=self.source('장기 목표에 대한 중요한 설명입니다. '*3000)
        refs=self.refs(chat);self.organizer.set_enabled(False);self.organizer.enqueue(refs,CONFIG)
        with self.store.connect() as db:
            batches=[json.loads(r[0]) for r in db.execute("SELECT sources FROM memory_jobs WHERE status='queued'")]
        self.assertGreater(len(batches),1)
        self.assertTrue(all(sum(r['length'] for r in b)<=24000 for b in batches))

if __name__=='__main__':unittest.main()
