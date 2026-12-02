import json
import os
from pathlib import Path
import sys
import tempfile
import threading
import unittest
from uuid import uuid4

sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from agent.chat_catalog import ChatCatalog
from agent.store import RunStore
from knowledge import KnowledgeVault
from provider import APIError

class ChatCatalogTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory(dir=os.environ.get('GPT_TEST_TMP'));base=Path(self.temp.name)
        self.store=RunStore(base);self.vault=KnowledgeVault(base);self.catalog=ChatCatalog(self.store)
    def tearDown(self):self.temp.cleanup()
    def chat(self,title):
        value=dict(id=str(uuid4()),title=title,revision=0,shared=True,messages=[
            dict(id=str(uuid4()),role='user',content='원문 내용',status='complete')])
        return self.vault.save(value)[0]
    def test_preferences_persist_without_rewriting_transcript(self):
        chat=self.chat('Original');before=self.vault.path(chat['id']).read_bytes()
        changed=self.catalog.update(chat,dict(title='  새 제목  ',pinned=True,archived=True),0)
        fresh=ChatCatalog(self.store).apply(self.vault.get(chat['id']))
        self.assertEqual(fresh['title'],'새 제목');self.assertTrue(fresh['pinned']);self.assertTrue(fresh['archived'])
        self.assertEqual(changed['preference_version'],1)
        self.assertEqual(self.vault.path(chat['id']).read_bytes(),before)
        self.assertEqual(self.vault.get(chat['id'])['revision'],chat['revision'])
    def test_stale_transcript_save_cannot_revert_title_or_pin(self):
        chat=self.chat('Original');self.catalog.update(chat,dict(title='Renamed',pinned=True),0)
        chat,_=self.vault.save(chat)
        presented=self.catalog.apply(chat)
        self.assertEqual(presented['title'],'Renamed');self.assertTrue(presented['pinned'])
    def test_archive_hides_only_navigation_and_restores_original(self):
        chat=self.chat('Archive');original=chat['messages']
        self.catalog.update(chat,dict(archived=True),0)
        self.assertEqual(self.catalog.listing(self.vault.all()),[])
        self.assertEqual(self.catalog.listing(self.vault.all(),True,True)[0]['id'],chat['id'])
        self.assertEqual(self.vault.all()[0]['messages'],original)
        self.catalog.update(chat,dict(archived=False),1)
        self.assertEqual(len(self.catalog.listing(self.vault.all())),1)
    def test_pin_and_unpin_order_uses_original_updated_time(self):
        old=self.chat('Old');new=self.chat('New')
        self.catalog.update(old,dict(pinned=True),0)
        self.assertEqual([c['id'] for c in self.catalog.listing(self.vault.all())],[old['id'],new['id']])
        self.catalog.update(old,dict(pinned=False),1)
        self.assertEqual([c['id'] for c in self.catalog.listing(self.vault.all())],[new['id'],old['id']])
    def test_deleted_chat_is_not_restored_by_orphan_preferences(self):
        chat=self.chat('Deleted');self.catalog.update(chat,dict(archived=True,pinned=True),0)
        self.vault.archive([dict(id=chat['id'],revision=chat['revision'])])
        self.assertEqual(self.catalog.listing(self.vault.all(),True),[])
        self.assertTrue(list((self.vault.root/'trash').glob(chat['id']+'-*.md')))
    def test_validation_and_optimistic_version(self):
        chat=self.chat('Test')
        for changes in ({'title':''},{'title':' '*4},{'title':'x'*201},{'pinned':1},{'archived':'true'},{'unknown':True},{}):
            with self.subTest(changes=changes),self.assertRaises(APIError):self.catalog.update(chat,changes,0)
        self.catalog.update(chat,dict(title='Saved'),0)
        with self.assertRaises(APIError) as raised:self.catalog.update(chat,dict(title='Lost'),0)
        self.assertEqual(raised.exception.status,409);self.assertEqual(self.catalog.apply(chat)['title'],'Saved')
    def test_concurrent_metadata_updates_do_not_silently_lose_a_change(self):
        chat=self.chat('Test');barrier=threading.Barrier(2);results=[]
        def run(change):
            barrier.wait()
            try:self.catalog.update(chat,change,0);results.append('saved')
            except APIError as exc:results.append(exc.status)
        threads=[threading.Thread(target=run,args=(c,)) for c in (dict(title='Name'),dict(pinned=True))]
        for t in threads:t.start()
        for t in threads:t.join()
        self.assertCountEqual(results,['saved',409])

if __name__=='__main__':unittest.main()
