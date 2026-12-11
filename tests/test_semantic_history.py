"""Semantic index lifecycle and automatic, grounded paraphrase recall. No paid calls."""
from copy import deepcopy
import json
import os
from pathlib import Path
import sqlite3
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch
from uuid import uuid4

sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
import app
from account import UsageLedger
from agent.semantic import SemanticHistory,OpenAIEmbeddings,DIMENSIONS,MODEL,NAMESPACE
from agent.store import TERMINAL
from knowledge import KnowledgeVault,VaultError
from provider import APIError
from test_chat_history import conversation,message,cleanup

FACT='토요일 아침마다 강변을 따라 30분씩 달려. 이 습관의 별명은 파란혜성이야.'
QUERY='내 유산소 루틴과 거기에 붙인 별칭 알려줘.'


class FixtureEmbeddings:
    """A deterministic semantic oracle for plumbing tests; live API tests check real meaning."""
    def __init__(self):self.calls=[]
    def available(self):return True
    def embed(self,texts):
        self.calls.append(list(texts));result=[]
        for text in texts:
            value=[0.0]*DIMENSIONS
            category=0 if ('강변' in text or '유산소' in text) else 1 if 'sqlite' in text else 2
            value[category]=1.0;result.append(value)
        return result


class SemanticTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory(dir=os.environ.get('GPT_TEST_TMP'));self.vault=KnowledgeVault(Path(self.temp.name))
        self.embedder=FixtureEmbeddings();self.vault.semantic=SemanticHistory(self.vault,self.embedder)
        self.vault.rollover_messages=8;self.vault.retain_messages=2
    def tearDown(self):cleanup(self.temp)
    def saved(self):
        original=conversation();original['messages'][0]['content']=FACT
        return original,self.vault.save(original)[0]
    def test_paraphrase_with_zero_keyword_hits_recovers_verified_archived_original(self):
        original,saved=self.saved()
        self.assertEqual(self.vault._keyword_search(QUERY,only=saved['id']),[])
        found=self.vault.search(QUERY,only=saved['id'],per_chat=6)
        self.assertEqual(found[0]['excerpt'],FACT);self.assertTrue(found[0]['backed_up'])
        self.assertEqual(found[0]['retrieval'],'semantic');self.assertEqual(found[0]['message_id'],original['messages'][0]['id'])
        count=len(self.embedder.calls)
        fresh=KnowledgeVault(self.vault.root);fresh.semantic=SemanticHistory(fresh,self.embedder)
        self.assertEqual(fresh.search(QUERY,only=saved['id'])[0]['excerpt'],FACT)
        self.assertEqual(len(self.embedder.calls),count)
        # Derived database holds vectors, hashes and locations, not a transcript body.
        self.assertNotIn(FACT.encode(),fresh.semantic.path.read_bytes())
    def test_unrelated_and_excluded_sources_never_reach_embedding_or_retrieval(self):
        original,saved=self.saved();before=len(self.embedder.calls)
        self.assertEqual(self.vault.search(QUERY,only=saved['id'],excluded_chats={saved['id']}),[])
        self.assertEqual(len(self.embedder.calls),before)
        results=self.vault.search(QUERY,only=saved['id'],exclude_messages={original['messages'][0]['id']})
        self.assertEqual(results,[]);self.assertFalse(any(FACT in batch for batch in self.embedder.calls))
        self.assertEqual(self.vault.search('sqlite',only=saved['id']),[])
        saved['shared']=False;self.vault.save(saved)
        count=len(self.embedder.calls);self.assertEqual(self.vault.search(QUERY),[]);self.assertEqual(len(self.embedder.calls),count)
    def test_edits_deletion_and_missing_index_cannot_resurrect_stale_facts(self):
        self.vault.rollover_messages=1000;original,saved=self.saved();self.vault.search(QUERY)
        saved['messages'][0]['content']='sqlite 데이터베이스를 사용해.';saved,_=self.vault.save(saved)
        self.assertEqual(self.vault.search(QUERY),[])
        self.vault.semantic.path.unlink()
        self.assertTrue(self.vault.search('sqlite'));self.assertEqual(self.vault.semantic.status()['status'],'ready')
        self.vault.archive([dict(id=saved['id'],revision=saved['revision'])]);self.assertEqual(self.vault.search('sqlite'),[])
    def test_failed_embedding_falls_back_with_explicit_degraded_status_and_no_original_change(self):
        _,saved=self.saved();before=self.vault.path(saved['id']).read_bytes()
        with patch.object(self.embedder,'embed',side_effect=APIError('offline',502)):
            result=self.vault.search('강변',only=saved['id'])
        self.assertIn('강변',result[0]['excerpt']);self.assertEqual(self.vault.semantic.status()['status'],'degraded')
        self.assertEqual(self.vault.path(saved['id']).read_bytes(),before)
    def test_long_message_window_hybrid_ranking_and_budget(self):
        self.vault.rollover_messages=1000;original=conversation(2)
        original['messages'][0]['content']='무관한 문장. '*400+FACT
        saved=self.vault.save(original)[0]
        found=self.vault.search(QUERY,only=saved['id'],budget=1200)
        self.assertIn(FACT,found[0]['excerpt']);self.assertGreater(found[0]['offset'],0)
        self.assertLessEqual(sum(len(s['excerpt']) for s in found),1200)
        self.assertEqual(self.vault.search('강변',only=saved['id'])[0]['retrieval'],'hybrid')
    def test_original_corruption_is_not_hidden_by_cached_vectors(self):
        _,saved=self.saved();self.vault.search(QUERY)
        segment=saved['history']['segments'][0];self.vault.history.path(saved['id'],segment).write_bytes(b'broken')
        with self.assertRaises(VaultError):self.vault.search(QUERY)
    def test_cancelled_index_makes_no_paid_call_and_keeps_sources(self):
        _,saved=self.saved();self.vault.search(QUERY,only=saved['id'],cancelled=lambda:True)
        self.assertEqual(self.embedder.calls,[]);self.assertEqual(self.vault.message(saved['id'],self.vault.page(saved['id'],0,1)['messages'][0]['id'])[1]['content'],FACT)
        self.assertEqual(self.vault.semantic.cooldown,0)
    def test_all_visible_messages_need_no_query_or_document_embedding(self):
        self.vault.rollover_messages=1000;original,saved=self.saved()
        self.assertEqual(self.vault.search(QUERY,only=saved['id'],exclude_messages={m['id'] for m in saved['messages']}),[])
        self.assertEqual(self.embedder.calls,[])
    def test_missing_vector_is_rebuilt_from_the_immutable_original(self):
        _,saved=self.saved();self.vault.search(QUERY)
        with self.vault.semantic.connect() as db:db.execute('DELETE FROM vectors')
        count=len(self.embedder.calls)
        self.assertEqual(self.vault.search(QUERY)[0]['excerpt'],FACT);self.assertGreater(len(self.embedder.calls),count)
    def test_separate_chats_can_index_concurrently(self):
        _,first=self.saved();_,second=self.saved();entered=threading.Event();release=threading.Event()
        old=self.embedder.embed
        def blocked(texts):
            if threading.current_thread().name=='slow-chat':entered.set();release.wait(5)
            return old(texts)
        self.embedder.embed=blocked
        worker=threading.Thread(name='slow-chat',target=lambda:self.vault.search(QUERY,only=first['id']))
        worker.start()
        try:
            self.assertTrue(entered.wait(3));self.assertTrue(self.vault.search(QUERY,only=second['id']));self.assertTrue(worker.is_alive())
        finally:release.set();worker.join(5)


class SemanticTransport:
    def __init__(self):self.requests=[]
    def generate(self,history,config,tools,instructions,*args,**kwargs):
        self.requests.append((deepcopy(history),instructions))
        recalled=json.loads(next(item['content'] for item in history if item.get('role') == 'developer').rsplit('\n',1)[-1]);source=next(s for s in recalled['sources'] if FACT in s['excerpt'])
        ref=recalled['evidence'][recalled['sources'].index(source)]
        call=dict(type='function_call',call_id=str(uuid4()),name='finish_answer',arguments=json.dumps(dict(sections=[dict(
            text='강변에서 30분 달리기, 별명은 파란혜성입니다.',kind='observed',evidence=[dict(id=ref['id'],quote=FACT,historical=False)])])))
        return dict(id='resp_'+str(uuid4()),model=config['model'],usage=dict(input_tokens=10,output_tokens=10,total_tokens=20),items=[call],calls=[call],text='')


class SemanticRunnerTests(unittest.TestCase):
    def test_automatic_paraphrase_recall_after_compaction_and_opt_out(self):
        with tempfile.TemporaryDirectory() as temp:
            server=app.ChatServer(0,Path(temp));router=server.agent.router;router.organizer.set_enabled(False)
            router.projects.policy.configure({'execution':{'evidence_level':'strict'}})
            server.vault.rollover_messages=8;server.vault.retain_messages=2
            server.vault.semantic=SemanticHistory(server.vault,FixtureEmbeddings())
            server.agent.transport=SemanticTransport()
            try:
                original=conversation();original['messages'][0]['content']=FACT;chat=server.vault.save(original)[0]
                chat['messages'].extend([message(QUERY),message('','assistant','pending')]);chat=server.vault.save(chat)[0]
                self.assertEqual(server.vault._keyword_search(QUERY,only=chat['id'],exclude_messages={chat['messages'][-2]['id']}),[])
                run=server.agent.create(dict(chat_id=chat['id'],answer_id=chat['messages'][-1]['id'],revision=chat['revision']))
                deadline=time.monotonic()+10
                while time.monotonic()<deadline:
                    result=server.agent.store.get(run['id'])
                    if result['status'] in TERMINAL:break
                    time.sleep(.02)
                self.assertEqual(result['status'],'completed',result['note']);self.assertIn('파란혜성',result['content'])
                history,instructions=server.agent.transport.requests[0]
                self.assertNotIn(FACT,json.dumps([i for i in history if i.get('role')!='developer'],ensure_ascii=False));self.assertIn(FACT,history[0]['content'])
                self.assertTrue(any(e['type']=='history.recalled' and e['data']['semantic']>0 for e in server.agent.store.events(run['id'])))
                result['config']['use_knowledge']=False
                with patch.object(server.vault.semantic,'search',side_effect=AssertionError('opt-out leaked')):
                    self.assertEqual(router.history_context(result),'')
                server.vault.semantic.blocked_chats=lambda:{cid for cid,_ in router.memory.blocked_sources()}
                fact=router.memory.upsert('global',None,'test.exercise',FACT,source_chat_id=chat['id'],source_message_id=original['messages'][0]['id'],evidence=FACT)
                router.memory.forget(fact['id'],fact['version'])
                count=len(server.vault.semantic.embedder.calls)
                self.assertEqual(server.vault.search(QUERY),[])
                self.assertEqual(len(server.vault.semantic.embedder.calls),count)
            finally:server.server_close()


class EmbeddingTransportTests(unittest.TestCase):
    def test_fixed_endpoint_receipt_and_out_of_order_vectors(self):
        with tempfile.TemporaryDirectory() as temp:
            ledger=UsageLedger(Path(temp));keys=type('Keys',(),dict(load=lambda self:'not-a-real-key'))()
            embedder=OpenAIEmbeddings(keys,ledger)
            from io import BytesIO
            values=[1.0]+[0.0]*(DIMENSIONS-1)
            response=dict(data=[dict(index=1,embedding=values),dict(index=0,embedding=values)],usage=dict(total_tokens=9))
            class Response(BytesIO):
                pass
            captured=[]
            class Opener:
                def open(self,req,timeout):captured.append(req);return Response(json.dumps(response).encode())
            with patch('agent.semantic.request.build_opener',return_value=Opener()):self.assertEqual(len(embedder.embed(['one','two'])),2)
            self.assertEqual(captured[0].full_url,'https://api.openai.com/v1/embeddings')
            self.assertEqual(json.loads(captured[0].data)['model'],MODEL)
            self.assertEqual(ledger.summary()['input_tokens'],9);self.assertEqual(ledger.summary()['requests'],1)


if __name__=='__main__':unittest.main()
