"""Project-scoped automatic recall, current source permissions and clickable provenance."""
import json
from pathlib import Path
import sys
import tempfile
import unittest
from uuid import uuid4

sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
import app
from agent.semantic import SemanticHistory
from test_chat_history import conversation,message
from test_semantic_history import FixtureEmbeddings,FACT,QUERY


class ProjectRecallTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory();self.server=app.ChatServer(0,Path(self.temp.name))
        self.router=self.server.agent.router;self.router.organizer.set_enabled(False)
        self.vault=self.server.vault;self.vault.rollover_messages=8;self.vault.retain_messages=2
        self.embedder=FixtureEmbeddings()
        self.vault.semantic=SemanticHistory(self.vault,self.embedder,blocked_chats=lambda:{cid for cid,_ in self.router.memory.blocked_sources()})
        self.project=self.router.projects.create('공유 작업');self.other=self.router.projects.create('다른 작업')
        original=conversation();original['title']='초기 제목';original['messages'][0]['content']=FACT
        self.source=self.vault.save(original)[0];self.source_id=original['messages'][0]['id']
        self.router.projects.for_chat(self.project['id'],self.source['id'])
        self.router.catalog.update(self.source,dict(title='운동 회의록'),0)
        current=dict(id=str(uuid4()),title='작업 대화',revision=0,shared=True,messages=[message(QUERY),message('','assistant','pending')])
        self.chat=self.vault.save(current)[0];self.router.projects.for_chat(self.project['id'],self.chat['id'])
        config=dict(source_message_id=self.chat['messages'][0]['id'],prompt=QUERY,use_knowledge=True,
            model=self.chat['model'],reasoning_effort=self.chat['reasoning_effort'],max_output_tokens=16384)
        self.run,_=self.server.agent.store.create(self.chat['id'],self.chat['messages'][-1]['id'],str(uuid4()),config,
            [dict(role='user',content=QUERY)],self.project['id'])
    def tearDown(self):self.server.server_close();self.temp.cleanup()
    def recall(self):
        text=self.router.history_context(self.run)
        return json.loads(text.rsplit('\n',1)[-1]) if text else dict(sources=[],evidence=[])
    def test_archived_peer_is_recalled_by_meaning_with_current_title_and_exact_source_link(self):
        self.assertEqual(self.vault._keyword_search(QUERY,only=self.source['id']),[])
        result=self.recall();source=result['sources'][0];ref=result['evidence'][0]
        self.assertEqual(source['chat_id'],self.source['id']);self.assertEqual(source['message_id'],self.source_id)
        self.assertEqual(source['title'],'운동 회의록');self.assertEqual(source['excerpt'],FACT)
        self.assertTrue(source['backed_up']);self.assertEqual(source['project_id'],self.project['id'])
        saved=self.router.evidence.get(ref['id'],self.run)
        self.assertEqual(saved['metadata']['locator'],'사용자 · 메시지 1')
        self.assertEqual(saved['metadata']['source_project_id'],self.project['id'])
        reference=self.router.evidence.reference(saved,FACT)
        self.assertIn('/?chat_id='+self.source['id']+'&message_id='+self.source_id,reference['links'])
        event=next(e for e in self.server.agent.store.events(self.run['id']) if e['type']=='history.recalled')
        self.assertEqual(event['data']['other_chats'],1)
    def test_different_project_and_unassigned_sources_are_not_embedded_or_recalled(self):
        self.router.projects.assign(self.source['id'],self.other['id'],self.project['id'])
        self.assertEqual(self.recall()['sources'],[]);self.assertEqual(self.embedder.calls,[])
        self.router.projects.assign(self.source['id'],None,self.other['id'])
        self.assertEqual(self.recall()['sources'],[]);self.assertEqual(self.embedder.calls,[])
    def test_shared_opt_out_deleted_and_pending_sources_do_not_leak(self):
        self.source['shared']=False;self.source=self.vault.save(self.source)[0]
        self.assertEqual(self.recall()['sources'],[]);self.assertEqual(self.embedder.calls,[])
        self.vault.archive([dict(id=self.source['id'],revision=self.source['revision'])])
        self.assertEqual(self.recall()['sources'],[])
        # A deleted member ID in project metadata is harmless; pending peer text is ineligible.
        peer=dict(id=str(uuid4()),title='작성 중',revision=0,shared=True,messages=[message(FACT,'assistant','pending')])
        peer=self.vault.save(peer)[0];self.router.projects.for_chat(self.project['id'],peer['id'])
        self.assertEqual(self.recall()['sources'],[]);self.assertEqual(self.embedder.calls,[])
    def test_project_and_run_memory_opt_out_make_no_embedding_calls(self):
        self.router.projects.configure(self.project['id'],dict(memory=False))
        self.assertEqual(self.recall()['sources'],[]);self.assertEqual(self.embedder.calls,[])
        self.router.projects.configure(self.project['id'],dict(memory=True));self.run['config']['use_knowledge']=False
        self.assertEqual(self.recall()['sources'],[]);self.assertEqual(self.embedder.calls,[])
    def test_forgotten_peer_is_blocked_before_embedding(self):
        fact=self.router.memory.upsert('global',None,'exercise',FACT,source_chat_id=self.source['id'],source_message_id=self.source_id,evidence=FACT)
        self.router.memory.forget(fact['id'],fact['version'])
        self.assertEqual(self.recall()['sources'],[]);self.assertEqual(self.embedder.calls,[])
    def test_source_moved_during_embedding_is_not_passed_to_the_model(self):
        original=self.embedder.embed;moved=False
        def embed(texts):
            nonlocal moved
            if not moved:self.router.projects.assign(self.source['id'],self.other['id'],self.project['id']);moved=True
            return original(texts)
        self.embedder.embed=embed
        self.assertEqual(self.recall()['sources'],[])
    def test_repeated_recall_does_not_reuse_another_messages_evidence_id(self):
        first=self.recall();first_ref=first['evidence'][0]['id']
        peer=dict(id=str(uuid4()),title='두 번째 대화',revision=0,shared=True,messages=[message(FACT+' 새 기록.')])
        peer=self.vault.save(peer)[0];self.router.projects.for_chat(self.project['id'],peer['id'])
        self.source['shared']=False;self.vault.save(self.source)
        second=self.recall();second_ref=second['evidence'][0]['id']
        self.assertNotEqual(first_ref,second_ref)
        self.assertEqual(self.router.evidence.get(first_ref)['metadata']['chat_id'],self.source['id'])
        self.assertEqual(self.router.evidence.get(second_ref)['metadata']['chat_id'],peer['id'])
    def test_lexical_fallback_obeys_project_scope(self):
        self.vault.semantic=None;self.run['config']['prompt']='강변'
        self.assertEqual(self.recall()['sources'][0]['chat_id'],self.source['id'])
        self.router.projects.assign(self.source['id'],self.other['id'],self.project['id'])
        self.assertEqual(self.recall()['sources'],[])


if __name__=='__main__':unittest.main()
