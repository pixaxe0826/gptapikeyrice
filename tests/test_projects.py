import json
import os
from pathlib import Path
import sys
import tempfile
import threading
import unittest
from uuid import uuid4,uuid5,NAMESPACE_URL
from types import SimpleNamespace as NS

sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from agent.workspaces import Workspaces
from agent.store import RunStore,encode,now
from agent.files import Files
from provider import APIError

class ProjectTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory(dir=os.environ.get('GPT_TEST_TMP'));self.base=Path(self.temp.name)
        self.store=RunStore(self.base/'data');self.projects=Workspaces(self.store,self.base/'data',self.base/'app')
    def tearDown(self):self.temp.cleanup()
    def test_two_chats_persist_same_project_directory_after_restart(self):
        p=self.projects.create('공동 작업',instructions='한국어로 설명하고 변경 후 확인.')
        a,b=str(uuid4()),str(uuid4())
        for chat in (a,b):self.projects.assign(chat,p['id'],None)
        restarted=Workspaces(self.store,self.base/'data',self.base/'app')
        self.assertEqual(restarted.for_chat(None,a),p['id']);self.assertEqual(restarted.for_chat(None,b),p['id'])
        files=Files(self.store,restarted);files.write(restarted.for_chat(None,a),'shared.txt','shared')
        self.assertEqual(files.read(restarted.for_chat(None,b),'shared.txt')['content'],'shared')
        self.assertEqual(restarted.get(p['id'])['instructions'],p['instructions'])
    def test_private_legacy_projects_stay_hidden_without_rewriting_config(self):
        chat=str(uuid4());pid=str(uuid5(NAMESPACE_URL,'gpt-local-chat:'+chat));p=self.projects.create('legacy',project_id=pid)
        with self.store.connect() as db:
            db.execute('DELETE FROM project_details WHERE project_id=?',(pid,))
            db.execute('INSERT INTO chat_projects VALUES(?,?)',(chat,pid))
            before=db.execute('SELECT config FROM projects WHERE id=?',(pid,)).fetchone()[0]
        self.assertFalse(self.projects.get(pid)['listed']);self.assertFalse(self.projects.all()[0]['listed'])
        with self.store.connect() as db:self.assertEqual(db.execute('SELECT config FROM projects WHERE id=?',(pid,)).fetchone()[0],before)
    def test_metadata_update_compare_and_swap_preserves_directory(self):
        p=self.projects.create('one',description='description',instructions='old')
        updated=self.projects.update(p['id'],'two','new description','new instructions',p['details_version'])
        self.assertEqual(updated['root'],p['root']);self.assertEqual(updated['details_version'],2)
        with self.assertRaises(APIError):self.projects.update(p['id'],'lost','','',p['details_version'])
        self.assertEqual(self.projects.get(p['id'])['instructions'],'new instructions')
    def test_move_compare_and_swap_and_detach_never_moves_files(self):
        a=self.projects.create('A');b=self.projects.create('B');chat=str(uuid4())
        Files(self.store,self.projects).write(a['id'],'keep.txt','preserve')
        self.projects.assign(chat,a['id'],None);self.projects.assign(chat,b['id'],a['id'])
        with self.assertRaises(APIError):self.projects.assign(chat,a['id'],a['id'])
        detached=self.projects.assign(chat,None,b['id'])
        self.assertFalse(detached['listed']);self.assertNotIn(detached['id'],(a['id'],b['id']))
        self.assertEqual((Path(a['root'])/'keep.txt').read_text(),'preserve')
        self.assertFalse((Path(b['root'])/'keep.txt').exists())
    def test_parallel_shared_file_edit_detects_conflict_and_keeps_winner(self):
        p=self.projects.create('concurrent');files=Files(self.store,self.projects);saved=files.write(p['id'],'counter','start')
        barrier=threading.Barrier(2);outcomes=[]
        def write(value):
            barrier.wait()
            try:files.write(p['id'],'counter',value,saved['content_hash']);outcomes.append('saved')
            except APIError as exc:outcomes.append(exc.status)
        threads=[threading.Thread(target=write,args=(v,)) for v in ('A','B')]
        for t in threads:t.start()
        for t in threads:t.join()
        self.assertCountEqual(outcomes,['saved',409])
    def test_secrets_and_app_directories_remain_blocked(self):
        with self.assertRaises(APIError):self.projects.create('unsafe',str(self.base/'data'))
        with self.assertRaises(APIError):self.projects.create('unsafe',str(self.base/'app'))
        with self.assertRaises(APIError):self.projects.create('secret',instructions='api_key=sk-proj-'+('a'*40))

    def test_global_execution_defaults_preserve_project_overrides(self):
        inherited = self.projects.create('Defaults')
        explicit = self.projects.create('Overrides')
        self.projects.configure(explicit['id'], {'check_command': ['python', 'override.py'], 'commands': True})
        rule = {'tool': 'git_push', 'decision': 'deny'}
        self.projects.policy.configure({
            'rules': [rule], 'execution': {'check_command': ['python', 'check.py'], 'commands': False},
        })
        restarted = Workspaces(self.store, self.base / 'data', self.base / 'app')
        self.assertFalse(restarted.get(inherited['id'])['config']['commands'])
        self.assertEqual(restarted.get(inherited['id'])['config']['check_command'], ['python', 'check.py'])
        self.assertTrue(restarted.get(explicit['id'])['config']['commands'])
        self.assertEqual(restarted.get(explicit['id'])['config']['check_command'], ['python', 'override.py'])
        with self.assertRaises(APIError):
            restarted.policy.configure({'rules': [], 'execution': {'commands': 'yes'}})
        self.assertEqual(restarted.policy.global_rules(), [rule])

if __name__=='__main__':unittest.main()
