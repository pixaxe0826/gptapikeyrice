"""Explicit later user decisions, reliable source clocks, conservative uncertainty and paired links."""
from copy import deepcopy
import json
from pathlib import Path
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch
from uuid import uuid4

sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
import app
from agent.semantic import SemanticHistory
from provider import APIError
from test_chat_history import message
from test_semantic_history import FixtureEmbeddings

OLD='이 서비스의 서버 포트는 3000으로 확정했어.'
NEW='이제는 서버 포트를 4400으로 변경해. 이전 3000 포트 결정은 취소해.'
QUERY='서버 포트는 무엇으로 정해졌고 무엇이 바뀌었지?'


def source_chat(server,project,text,title,stamp=None,role='user',chat_id=None):
    chat=server.vault.save(dict(id=chat_id or str(uuid4()),title=title,revision=0,shared=True,messages=[message(text,role),message('확인','assistant')]))[0]
    server.agent.router.projects.for_chat(project['id'],chat['id'])
    if stamp:
        config=dict(model=chat['model'],source_message_id=chat['messages'][0]['id'],prompt=text)
        with patch('agent.store.now',return_value=stamp):
            run,_=server.agent.store.create(chat['id'],chat['messages'][-1]['id'],str(uuid4()),config,[],project['id'])
        server.agent.store.update(run['id'],status='completed')
    return chat


class DecisionTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory();self.server=app.ChatServer(0,Path(self.temp.name));self.router=self.server.agent.router
        self.router.organizer.set_enabled(False);self.project=self.router.projects.create('서버 작업')
        self.server.vault.semantic=SemanticHistory(self.server.vault,FixtureEmbeddings())
        self.before=source_chat(self.server,self.project,OLD,'이전 회의','2026-11-01T01:00:00+00:00')
        self.after=source_chat(self.server,self.project,NEW,'최근 회의','2026-11-02T01:00:00+00:00',chat_id='ffffffff-ffff-ffff-ffff-ffffffffffff')
        self.chat=self.server.vault.save(dict(id=str(uuid4()),title='현재 작업',revision=0,shared=True,messages=[message(QUERY),message('','assistant','pending')]))[0]
        self.router.projects.for_chat(self.project['id'],self.chat['id'])
        cfg=dict(model=self.chat['model'],reasoning_effort=self.chat['reasoning_effort'],prompt=QUERY,source_message_id=self.chat['messages'][0]['id'],use_knowledge=True,max_output_tokens=16384)
        self.run,_=self.server.agent.store.create(self.chat['id'],self.chat['messages'][-1]['id'],str(uuid4()),cfg,[dict(role='user',content=QUERY)],self.project['id'])
    def tearDown(self):self.server.server_close();self.temp.cleanup()
    def data(self):return json.loads(self.router.history_context(self.run).rsplit('\n',1)[-1])
    def reference(self,chat,text):
        data=self.data();i=next(i for i,s in enumerate(data['sources']) if s['chat_id']==chat['id'] and text in s['excerpt'])
        return dict(id=data['evidence'][i]['id'],quote=text)
    def change(self,previous=None,latest=None,status='updated'):
        return dict(topic='서버 포트',change='서버 포트를 3000에서 4400으로 변경했습니다.',status=status,
            previous=previous or self.reference(self.before,OLD),latest=latest or self.reference(self.after,NEW))
    def finish(self,change):
        return self.router.execute('finish_with_decisions',dict(sections=[dict(text='현재 서버 포트는 4400입니다.',kind='observed',evidence=[dict(change['latest'],historical=False)])],changes=[change]),self.run,lambda:False)
    def test_newest_decision_and_both_original_links_are_preserved(self):
        data=self.data();self.assertEqual(data['sources'][0]['chat_id'],self.after['id'])
        changed=self.change();result=self.finish(changed)
        self.assertEqual(result['status'],'grounded');self.assertIn('결정 변경',result['answer'])
        for chat in (self.before,self.after):self.assertIn('/?chat_id='+chat['id']+'&message_id='+chat['messages'][0]['id'],result['answer'])
        with self.server.agent.store.connect() as db:
            row=db.execute('SELECT sections FROM evidence_answers WHERE run_id=?',(self.run['id'],)).fetchone()
        self.assertEqual(json.loads(row[0])[-1]['decision_change']['status'],'updated')
    def test_chat_save_time_and_late_extraction_do_not_make_the_old_decision_newer(self):
        self.before['title']='오늘 다시 저장한 오래된 회의';self.server.vault.save(self.before)
        self.assertEqual(self.data()['sources'][0]['chat_id'],self.after['id'])
        changed=self.change();changed['previous'],changed['latest']=changed['latest'],changed['previous']
        with self.assertRaises(APIError):self.finish(changed)
    def test_unknown_cross_chat_dates_require_unresolved(self):
        unknown=source_chat(self.server,self.project,'이제는 서버 포트를 4500으로 변경해.','날짜 없는 가져온 기록')
        latest=self.reference(unknown,unknown['messages'][0]['content'])
        with self.assertRaises(APIError):self.finish(self.change(latest=latest))
        result=self.finish(self.change(latest=latest,status='unresolved'))
        self.assertIn('확인 필요',result['answer']);self.assertNotIn('| 현재 |',result['answer'])
    def test_question_hypothesis_and_assistant_suggestion_cannot_override(self):
        for text,role in [('서버 포트를 4500으로 변경하면 어때?','user'),('만약 서버 포트를 변경하면 4500으로 확정하자.','user'),('서버 포트를 4500으로 확정하지 않았어.','user'),('이제는 서버 포트를 4500으로 변경해.','assistant')]:
            with self.subTest(text=text):
                peer=source_chat(self.server,self.project,text,'제안','2026-11-03T01:00:00+00:00',role)
                with self.assertRaises(APIError):self.finish(self.change(latest=self.reference(peer,text)))
    def test_truncated_negation_and_quoted_document_are_not_new_decisions(self):
        for text,quote in [('서버 포트를 4400으로 사용하지 않기로 확정했어.','서버 포트를 4400으로 사용'),('> 이제는 서버 포트를 4500으로 변경해.','이제는 서버 포트를 4500으로 변경해.')]:
            peer=source_chat(self.server,self.project,text,'인용','2026-11-04T01:00:00+00:00')
            with self.assertRaises(APIError):self.finish(self.change(latest=self.reference(peer,quote)))
    def test_same_chat_order_works_without_inventing_a_timestamp(self):
        peer=self.server.vault.save(dict(id=str(uuid4()),title='단일 과거 채팅',revision=0,shared=True,messages=[message(OLD),message(NEW)]))[0]
        self.router.projects.for_chat(self.project['id'],peer['id'])
        a=self.reference(peer,OLD)
        # Capture the second original explicitly; both messages have no run timestamp.
        data=self.data();i=next(i for i,s in enumerate(data['sources']) if s['message_id']==peer['messages'][1]['id'])
        b=dict(id=data['evidence'][i]['id'],quote=NEW)
        result=self.finish(self.change(a,b));self.assertIn('결정 변경',result['answer']);self.assertIn('발언 시각 미상',result['answer'])
    def test_backfill_uses_original_hash_and_survives_restart(self):
        with self.server.agent.store.connect() as db:db.execute('DELETE FROM message_clock');db.execute('UPDATE message_clock_progress SET last_row=0')
        result=self.data();source=next(s for s in result['sources'] if s['chat_id']==self.before['id'])
        self.assertEqual(source['submitted_at'],'2026-11-01T01:00:00+00:00')
        self.before['messages'][0]['content']='포트는 현재 미정이야.';self.server.vault.save(self.before)
        times=self.router.decisions.clock.times({self.before['id']})
        import hashlib
        key=(self.before['id'],self.before['messages'][0]['id'],hashlib.sha256('포트는 현재 미정이야.'.encode()).hexdigest())
        self.assertNotIn(key,times)
    def test_recent_decision_is_not_buried_by_many_old_high_ranked_matches(self):
        for i in range(28):source_chat(self.server,self.project,OLD,'서버 포트 회의 '+str(i),'2026-10-01T01:00:00+00:00')
        members=set(self.router.projects.assignments())
        normal=self.server.vault.search(QUERY,chat_ids=members,limit=6,exclude_messages={self.chat['messages'][0]['id'],self.chat['messages'][-1]['id']})
        self.assertNotIn(self.after['id'],{s['chat_id'] for s in normal})
        calls=len(self.server.vault.semantic.embedder.calls)
        self.assertEqual(self.data()['sources'][0]['chat_id'],self.after['id'])
        self.assertEqual(len(self.server.vault.semantic.embedder.calls),calls)
    def test_current_explicit_instruction_overrides_an_undated_past_record(self):
        old=source_chat(self.server,self.project,OLD,'날짜 미상 이전 기록')
        self.chat=self.server.vault.save(dict(id=str(uuid4()),title='명시적 변경 지시',revision=0,shared=True,messages=[message(NEW),message('','assistant','pending')]))[0]
        self.router.projects.for_chat(self.project['id'],self.chat['id'])
        cfg=dict(self.run['config'],prompt=NEW,source_message_id=self.chat['messages'][0]['id'])
        self.run,_=self.server.agent.store.create(self.chat['id'],self.chat['messages'][-1]['id'],str(uuid4()),cfg,[dict(role='user',content=NEW)],self.project['id'])
        change=self.change(self.reference(old,OLD),self.reference(self.chat,NEW))
        validated=self.router.decisions.validate(self.run,[change])
        self.assertEqual(validated[0]['order_basis'],'current_instruction')
    def test_archival_rollover_keeps_the_original_clock_and_decision_pair(self):
        self.server.vault.rollover_messages=8;self.server.vault.retain_messages=2
        for chat in (self.before,self.after):
            chat['messages'].extend(message('그 밖의 작업 기록 '+str(i)) for i in range(8))
            self.server.vault.save(chat)
        result=self.finish(self.change())
        self.assertIn('2026-11-01T01:00:00+00:00',result['answer']);self.assertIn('2026-11-02T01:00:00+00:00',result['answer'])
    def test_parallel_first_backfill_is_atomic_without_read_to_write_lock_failures(self):
        from agent.chronology import Chronology
        import agent.chronology as chronology
        with self.server.agent.store.connect() as db:db.execute('DELETE FROM message_clock');db.execute('UPDATE message_clock_progress SET last_row=0')
        gate=threading.Barrier(2);state=threading.local();original=chronology.record;errors=[]
        def record(*args):
            if not getattr(state,'entered',False):state.entered=True;time.sleep(.08)
            return original(*args)
        def work():
            try:gate.wait(timeout=3);Chronology(self.server.agent.store).sync()
            except Exception as exc:errors.append(str(exc))
        with patch('agent.chronology.record',record):
            threads=[threading.Thread(target=work) for _ in range(2)]
            for thread in threads:thread.start()
            for thread in threads:thread.join(5)
        self.assertEqual(errors,[]);self.assertFalse(any(t.is_alive() for t in threads))
        with self.server.agent.store.connect() as db:self.assertEqual(db.execute('SELECT count(*) FROM message_clock').fetchone()[0],3)


class DecisionTransport:
    def __init__(self):self.requests=[]
    def generate(self,history,config,tools,instructions,*args,**kwargs):
        self.requests.append((deepcopy(history),instructions));data=json.loads(next(item['content'] for item in history if item.get('role') == 'developer').rsplit('\n',1)[-1])
        def ref(text):
            i=next(i for i,s in enumerate(data['sources']) if s['excerpt']==text)
            return dict(id=data['evidence'][i]['id'],quote=text)
        previous=ref(OLD);latest=ref(NEW)
        payload=dict(sections=[dict(text='현재 서버 포트는 4400입니다.',kind='observed',evidence=[dict(latest,historical=False)])],
            changes=[dict(topic='서버 포트',change='기존 3000을 취소하고 4400으로 변경했습니다.',previous=previous,latest=latest,status='updated')])
        call=dict(type='function_call',call_id=str(uuid4()),name='finish_with_decisions',arguments=json.dumps(payload))
        return dict(id='resp_'+str(uuid4()),model=config['model'],usage=dict(input_tokens=10,output_tokens=10,total_tokens=20),items=[call],calls=[call],text='')


if __name__=='__main__':unittest.main()
