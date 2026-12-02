import json
import os
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from uuid import uuid4

sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from agent.store import RunStore
from agent.workspaces import Workspaces
from agent.memory import MemoryService
from agent.context import compact
from knowledge import KnowledgeVault
from provider import APIError


class MemoryTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory(dir=os.environ.get('GPT_TEST_TMP'));base=Path(self.temp.name)
        self.store=RunStore(base);self.vault=KnowledgeVault(base);self.projects=Workspaces(self.store,base,base/'app');self.project=self.projects.create('memory')
        self.memory=MemoryService(self.store,self.vault,self.projects)
    def tearDown(self):self.temp.cleanup()
    def source(self,text,shared=True):
        chat={'id':str(uuid4()),'revision':0,'title':'Memory source','shared':shared,'concepts':[],
              'model':'gpt-6.1-sol','reasoning_effort':'xhigh','messages':[{'id':str(uuid4()),'role':'user','content':text,'status':'complete'}]}
        return self.vault.save(chat)[0]
    def save(self,chat,key,content,version=None):
        return self.memory.upsert('project',self.project['id'],key,content,version,chat['id'],chat['messages'][0]['id'],chat['messages'][0]['content'])
    def test_cross_chat_update_tombstone_and_restart(self):
        first=self.source('기억해. 프로젝트 이름은 별빛이야.');saved=self.save(first,'name','별빛')
        self.assertEqual(self.memory.search('프로젝트 별빛',self.project['id'])[0]['content'],'별빛')
        second=self.source('프로젝트 이름을 달빛으로 수정해서 기억해.');updated=self.save(second,'name','달빛',saved['version'])
        with self.assertRaises(APIError):self.save(first,'name','별빛',saved['version'])
        self.assertFalse(self.memory.search('별빛',self.project['id']))
        self.memory.forget(updated['id'],updated['version'])
        restarted=MemoryService(self.store,self.vault,self.projects)
        self.assertFalse(restarted.search('달빛',self.project['id']))
        with self.assertRaises(APIError):self.save(second,'name','달빛',updated['version']+1)
        third=self.source('달빛을 다시 기억해.');self.save(third,'name','달빛',updated['version']+1)
        self.assertEqual(restarted.search('달빛',self.project['id'])[0]['content'],'달빛')
    def test_shared_source_edit_and_fabricated_fact(self):
        chat=self.source('앞으로 한국어를 선호한다고 기억해.');saved=self.save(chat,'language','한국어')
        with self.assertRaises(APIError):self.save(chat,'invented','never said')
        chat['messages'][0]['content']='앞으로 영어를 선호한다고 기억해.';self.vault.save(chat)
        self.assertFalse(self.memory.search('한국어',self.project['id']))
        self.assertEqual(self.memory.all(self.project['id'],True)[0]['status'],'review_required')
        excluded=self.source('기억해. 비공유 데이터.',False)
        with self.assertRaises(APIError):self.save(excluded,'private','비공유')
    def test_korean_aliases_and_project_separation(self):
        chat=self.source('기억해. 응답은 한국어로.');self.save(chat,'언어','한국어')
        self.assertTrue(self.memory.search('한국',self.project['id']))
        other=self.projects.create('other');self.assertFalse(self.memory.search('한국',other['id']))
        global_record=self.memory.upsert('global',None,'preference','짧은 답변',manual=True)
        self.assertTrue(self.memory.search('짧은',other['id']))
    def test_index_failure_does_not_resurrect_deleted_memory(self):
        saved=self.memory.upsert('global',None,'keep','temporary',manual=True)
        self.memory.flush_index=lambda:None
        self.memory.forget(saved['id'],saved['version'])
        with self.store.connect() as db:self.assertTrue(db.execute('SELECT 1 FROM memory_fts WHERE id=?',(saved['id'],)).fetchone())
        self.assertFalse(self.memory.search('temporary',self.project['id']))
    def test_missing_index_falls_back_to_authoritative_memory_and_rebuilds(self):
        saved=self.memory.upsert('global',None,'language','한국어',manual=True)
        with self.store.connect() as db:db.execute('DROP TABLE memory_fts')
        self.assertEqual(self.memory.search('한국',self.project['id'])[0]['id'],saved['id'])
        restarted=MemoryService(self.store,self.vault,self.projects)
        with self.store.connect() as db:self.assertTrue(db.execute('SELECT 1 FROM memory_fts WHERE id=?',(saved['id'],)).fetchone())
        restarted.forget(saved['id'],saved['version']);self.assertFalse(restarted.search('한국',self.project['id']))


class CompactionTests(unittest.TestCase):
    def test_complete_call_pairs_preserved_and_no_progress_rejected(self):
        history=[{'role':'user','content':'Goal: fix test. '+'a'*15000}]
        for index in range(5):history.extend([{'type':'function_call','call_id':str(index),'name':'read_file','arguments':'{}'}, {'type':'function_call_output','call_id':str(index),'output':'x'*5000}])
        run={'id':'test','project_id':'project','config':{'context_chars':18000,'max_output_tokens':8000}}
        events=[]
        manager=SimpleNamespace(generate=lambda *a,**k:{'id':'summary','text':'Goal fix test. Failed test remains pending.'},record_aux=lambda *a:None,
            store=SimpleNamespace(event=lambda *a:events.append(a),update=lambda *a,**k:None))
        processes=SimpleNamespace(list=lambda _:[])
        result=compact(history,run,manager,processes);calls=set()
        for item in result:
            if item.get('type')=='function_call':calls.add(item['call_id'])
            if item.get('type')=='function_call_output':self.assertIn(item['call_id'],calls);calls.remove(item['call_id'])
        self.assertFalse(calls);self.assertLess(len(json.dumps(result)),18000);self.assertTrue(events)
        with self.assertRaises(APIError):compact([{'role':'user','content':'x'*50000}],run,manager,processes)

if __name__=='__main__':unittest.main()
