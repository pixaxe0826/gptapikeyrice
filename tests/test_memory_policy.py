"""Grounded compression, chronology, context packing and original-turn recall."""
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from types import SimpleNamespace as NS
from unittest.mock import patch
from uuid import uuid4

sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from agent.memory import MemoryService
from agent.memory_policy import SEPARATOR
from agent.organizer import MemoryOrganizer
from agent.store import RunStore
from agent.workspaces import Workspaces
from agent.tools import ToolRouter
from knowledge import KnowledgeVault
from provider import APIError

CONFIG=dict(model='gpt-6.1-sol',reasoning_effort='xhigh',max_output_tokens=16384)
FACET=dict(section='self',topic_key='preferences',topic_title='선호',fact_type='preference',importance=3)


class MemoryPolicyTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory(dir=os.environ.get('GPT_TEST_TMP'))
        base=Path(self.temp.name)
        self.store=RunStore(base);self.vault=KnowledgeVault(base)
        self.projects=Workspaces(self.store,base,base/'app');self.project=self.projects.create('memory')
        self.memory=MemoryService(self.store,self.vault,self.projects)
        self.manager=NS(server=NS(vault=self.vault,settings=NS(load=lambda:CONFIG),store=NS(path=base/'no-key')))
        self.organizer=MemoryOrganizer(self.memory,self.manager)
        self.organizer.set_enabled(False)
        self.organizer.cancelled.clear()
    def tearDown(self):
        if hasattr(self,'router'):self.router.close()
        self.organizer.close();self.temp.cleanup()
    def chat(self,*texts,project=None):
        chat=self.vault.save(dict(id=str(uuid4()),title='Memory',revision=0,shared=True,
            messages=[dict(id=str(uuid4()),role='user',status='complete',content=t) for t in texts]))[0]
        self.projects.for_chat(project or self.project['id'],chat['id'])
        return chat
    def remember(self,chat,content=None,**kwargs):
        message=chat['messages'][0]
        values=dict(scope='global',project_id=None,key='reply.language',content=content or message['content'],
            source_chat_id=chat['id'],source_message_id=message['id'],evidence=message['content'],facet=FACET)
        values.update(kwargs)
        return self.memory.upsert(**values)
    def propose(self,chat,content=None,**kwargs):
        ref=self.organizer._refs(chat,chat['messages'][0],self.project['id'])[0]
        values=dict(source_id=ref['source_id'],key='reply.language',content=content or chat['messages'][0]['content'],
            evidence=chat['messages'][0]['content'],scope='global',**FACET,target_id='',candidate=False,correction=False)
        values.update(kwargs)
        return self.organizer._apply([values],self.organizer._load_sources([ref]),self.memory.all(include_candidates=True))
    def test_distant_whole_sentences_compress_with_recoverable_quotes_after_restart(self):
        first='답변은 한국어로 해줘.';last='코드는 실행해서 확인해줘.'
        original=first+'\n'+('오늘의 일회성 잡담입니다. '*120)+'\n'+last
        chat=self.chat(original);content=SEPARATOR.join([first,last])
        self.assertEqual(self.propose(chat,content,fragments=[first,last]),(1,0))
        row=MemoryService(self.store,self.vault,self.projects).all()[0]
        self.assertEqual(row['content'],content);self.assertEqual(row['evidence'],original)
        self.assertLess(row['compression']['content_chars'],row['compression']['source_chars']//10)
        quotes=[row['evidence'][p['start']:p['end']] for p in row['compression']['spans']]
        self.assertEqual(quotes,[first,last]);self.assertEqual(self.vault.get(chat['id'])['messages'][0]['content'],original)
    def test_invented_reordered_and_partial_sentence_compression_is_rejected(self):
        chat=self.chat('답변은 한국어로 해줘. 코드는 실행해서 확인해줘.')
        for fragments in (['나는 의사입니다.'],['한국어로 해줘.'],['답변은 한국어로'],
                          ['코드는 실행해서 확인해줘.','답변은 한국어로 해줘.']):
            with self.subTest(fragments=fragments):
                with self.assertRaises(APIError):self.remember(chat,SEPARATOR.join(fragments),fragments=fragments)
        self.assertEqual(self.memory.all(),[])
    def test_dropped_negation_or_exception_requires_review_and_cannot_replace_active(self):
        chat=self.chat('Windows를 사용하지 않아.')
        row=self.remember(chat,'Windows를 사용')
        self.assertEqual(row['status'],'candidate');self.assertEqual(self.memory.all(),[])
        original=self.chat('답변은 한국어로 해줘.');active=self.remember(original, key='language')
        with self.assertRaises(APIError):self.remember(chat,'Windows를 사용',key='language',expected_version=active['version'])
        self.assertEqual(next(r for r in self.memory.all() if r['id']==active['id'])['content'],active['content'])
        text='파일을 자동으로 정리해. 단, 삭제하지 마. 보고서는 보관해.'
        conditional=self.chat(text);fragments=['파일을 자동으로 정리해.','보고서는 보관해.']
        candidate=self.remember(conditional,SEPARATOR.join(fragments),key='cleanup',fragments=fragments)
        self.assertEqual(candidate['status'],'candidate')
    def test_narrow_evidence_cannot_hide_negation_outside_the_quote(self):
        chat=self.chat('Windows를 사용하지 않아.')
        row=self.remember(chat,'Windows를 사용',evidence='Windows를 사용')
        self.assertEqual(row['status'],'candidate')
        self.assertEqual(self.memory.all(),[])
    def test_decimal_and_filename_dots_are_not_sentence_boundaries(self):
        for text,quote in [('제한은 3.14초야.','14초야.'),('설정은 config.json에서 읽어.','json에서 읽어.')]:
            chat=self.chat(text)
            with self.assertRaises(APIError):self.remember(chat,quote,evidence=quote,fragments=[quote])
    def test_context_selects_old_relevant_fact_and_packs_complete_json_without_evidence_bloat(self):
        relevant=self.memory.upsert('project',self.project['id'],'odyssey.port','Odyssey 서버 포트는 4300.',manual=True)
        for i in range(35):
            self.memory.upsert('project',self.project['id'],f'unrelated.{i}','다른 주제 설명 '+str(i)+' 문장입니다. '*180,manual=True)
        run=dict(project_id=self.project['id'],config=dict(prompt='Odyssey 포트',use_knowledge=True))
        context=self.memory.context(run);payload=context.split('\n',1)[1];rows=json.loads(payload)
        self.assertLessEqual(len(payload),12000);self.assertIn(relevant['id'],[r['id'] for r in rows])
        self.assertTrue(all('evidence' not in r and 'source_hash' not in r for r in rows))
        self.assertTrue(all(r['content'] in {m['content'] for m in self.memory.all()} for r in rows))
        self.assertEqual(self.memory.context(dict(run,config=dict(use_knowledge=False))),'')
    def test_older_message_does_not_overwrite_later_correction_in_same_chat(self):
        chat=self.chat('이제는 답변을 영어로 변경해.','이제는 답변을 한국어로 변경해.')
        active=self.remember(chat,chat['messages'][1]['content'],source_message_id=chat['messages'][1]['id'],evidence=chat['messages'][1]['content'])
        self.assertEqual(self.propose(chat,target_id=active['id'],correction=True),(1,0))
        self.assertEqual(self.memory.all()[0]['content'],chat['messages'][1]['content'])
        candidate=next(r for r in self.memory.all(include_candidates=True) if r['status']=='candidate')
        self.assertEqual(candidate['conflict_with'],active['id'])
    def test_cross_chat_chronology_uses_original_run_time_not_later_rescan(self):
        old=self.chat('이제는 답변을 영어로 변경해.');new=self.chat('답변은 한국어로 해줘.')
        for chat,date in ((old,'2026-12-01T00:00:00+00:00'),(new,'2026-12-03T00:00:00+00:00')):
            run,_=self.store.create(chat['id'],str(uuid4()),str(uuid4()),dict(CONFIG,source_message_id=chat['messages'][0]['id']),[],self.project['id'])
            with self.store.connect() as db:db.execute('UPDATE runs SET created_at=? WHERE id=?',(date,run['id']))
        active=self.remember(new)
        self.assertEqual(self.propose(old,target_id=active['id'],correction=True),(1,0))
        self.assertEqual(self.memory.all()[0]['content'],new['messages'][0]['content'])
    def test_project_batches_and_extraction_snapshot_do_not_mix_other_project_facts(self):
        other=self.projects.create('other')
        a=self.chat('이 프로젝트는 한국어로 구현해.')
        b=self.chat('다른 프로젝트는 영어로 구현해.',project=other['id'])
        refs=self.organizer._refs(a,a['messages'][0],self.project['id'])+self.organizer._refs(b,b['messages'][0],other['id'])
        self.organizer.enqueue(refs,CONFIG)
        with self.store.connect() as db:batches=[json.loads(r[0]) for r in db.execute("SELECT sources FROM memory_jobs WHERE status='queued'")]
        self.assertEqual(len(batches),2);self.assertTrue(all(len({r['project_id'] for r in batch})==1 for batch in batches))
        foreign=self.memory.upsert('project',other['id'],'foreign','다른 프로젝트의 결정',manual=True)
        own=self.memory.upsert('project',self.project['id'],'own','이 프로젝트의 결정',manual=True)
        snapshot=self.organizer._snapshot(self.organizer._load_sources(refs[:1]))
        self.assertIn(own['id'],[r['id'] for r in snapshot]);self.assertNotIn(foreign['id'],[r['id'] for r in snapshot])
    def test_accept_compressed_correction_preserves_spans_and_manual_edit_clears_them(self):
        active=self.remember(self.chat('답변은 영어로 해줘.'))
        quotes=['답변은 한국어로 해줘.','코드는 실행해줘.']
        candidate=self.remember(self.chat(quotes[0]+' 잡담입니다. '+quotes[1]),SEPARATOR.join(quotes),
            key='review.language',candidate=True,fragments=quotes,facet=dict(FACET,conflict_with=active['id']))
        self.memory.accept(candidate['id'],candidate['version'],active['version'])
        accepted=self.memory.all()[0]
        self.assertEqual(accepted['id'],active['id']);self.assertEqual(accepted['compression']['content_chars'],len(accepted['content']))
        updated=self.memory.upsert('global',None,active['key'],'직접 수정한 기억',accepted['version'],manual=True)
        self.assertNotIn('compression',next(r for r in self.memory.all() if r['id']==updated['id']))
    def test_source_validation_reads_each_chat_once_per_selection(self):
        chat=self.chat('원문은 한국어 선호와 코드 실행 확인을 포함한다.')
        for i in range(8):self.remember(chat,key=f'fact.{i}')
        with patch.object(self.vault,'get',wraps=self.vault.get) as get:
            self.assertEqual(len(self.memory.all()),8)
        self.assertEqual(get.call_count,1)
    def test_current_chat_recall_returns_multiple_original_turns_and_excludes_question(self):
        chat=self.chat('Odyssey 포트는 4300으로 정했어.','Odyssey 프리뷰 포트는 4301이야.','Odyssey 포트를 전에 뭐라고 했지?')
        base=Path(self.temp.name)
        router=ToolRouter(NS(store=self.store,server=self.manager.server),base,base/'app')
        self.router=router
        run=dict(project_id=self.project['id'],chat_id=chat['id'],answer_id=str(uuid4()),
                 config=dict(source_message_id=chat['messages'][-1]['id'],use_knowledge=True))
        result=ToolRouter.execute(router,'search_chats',dict(query='Odyssey 포트'),run,lambda:False)
        self.assertEqual({r['message_index'] for r in result['sources']},{0,1})
        self.assertNotIn(chat['messages'][-1]['id'],[r['message_id'] for r in result['sources']])
        original=ToolRouter.execute(router,'read_chat',dict(chat_id=chat['id'],offset=0,limit=2),run,lambda:False)
        self.assertEqual(original['messages'][0]['content'],chat['messages'][0]['content'])
        run['config']['use_knowledge']=False
        with self.assertRaises(APIError):ToolRouter.execute(router,'search_chats',dict(query='Odyssey'),run,lambda:False)


if __name__=='__main__':unittest.main()
