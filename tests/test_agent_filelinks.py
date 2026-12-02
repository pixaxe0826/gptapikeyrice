"""File-link resolution stays inside the originating answer's project."""
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch
from uuid import uuid4

sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from agent.files import Files
from agent.filelinks import resolve_links
from agent.store import RunStore
from agent.workspaces import Workspaces
from knowledge import KnowledgeVault
from provider import APIError


class FileLinkTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory(dir=os.environ.get('GPT_TEST_TMP'));self.root=Path(self.temp.name)
        data=self.root/'data';self.store=RunStore(data);self.vault=KnowledgeVault(data)
        self.projects=Workspaces(self.store,data,self.root/'app');self.files=Files(self.store,self.projects)
        self.first=self.projects.create('original');self.second=self.projects.create('selected later')
        self.answer=str(uuid4())
        self.chat={'id':str(uuid4()),'title':'file link regression','revision':0,'shared':False,'concepts':[],
            'model':'gpt-6.1-sol','reasoning_effort':'xhigh','messages':[
                {'id':str(uuid4()),'role':'user','content':'make a report','status':'complete'},
                {'id':self.answer,'role':'assistant','content':'[점검 보고서](aiac-site-report.md)','status':'complete'}]}
        self.chat,_=self.vault.save(self.chat)
        self.run,_=self.store.create(self.chat['id'],self.answer,str(uuid4()),
            {'model':'gpt-6.1-sol','reasoning_effort':'xhigh'},[],self.first['id'])
        self.projects.for_chat(self.second['id'],self.chat['id'])
        self.files.write(self.first['id'],'aiac-site-report.md','# ORIGINAL_REPORT')
        self.files.write(self.second['id'],'aiac-site-report.md','# DIFFERENT_REPORT')
    def tearDown(self):self.temp.cleanup()
    def resolve(self,*targets,message_id=None):
        return resolve_links(self.store,self.projects,self.files,self.vault,self.chat['id'],
                             message_id or self.answer,list(targets))['links']

    def test_relative_report_link_uses_originating_run_and_does_not_switch_project(self):
        value=self.resolve('aiac-site-report.md')[0]
        self.assertEqual(value['status'],'available');self.assertEqual(value['project_id'],self.first['id'])
        self.assertNotIn('ORIGINAL_REPORT',json.dumps(value))
        with self.store.connect() as db:
            selected=db.execute('SELECT project_id FROM chat_projects WHERE chat_id=?',(self.chat['id'],)).fetchone()[0]
        self.assertEqual(selected,self.second['id'])

    def test_encoded_korean_paths_fragments_and_file_uri(self):
        self.files.write(self.first['id'],'reports/점검 보고서.md','# report')
        values=self.resolve('reports/%EC%A0%90%EA%B2%80%20%EB%B3%B4%EA%B3%A0%EC%84%9C.md#L2',
                            (Path(self.first['root'])/'reports/점검 보고서.md').as_uri())
        self.assertTrue(all(value['status']=='available' for value in values))
        self.assertTrue(all(value['path']=='reports/점검 보고서.md' for value in values))

    def test_download_link_cannot_choose_a_different_project(self):
        value=self.resolve('/api/files/download?project_id='+self.second['id']+'&path=aiac-site-report.md')[0]
        self.assertEqual(value['project_id'],self.first['id'])

    def test_traversal_secrets_and_remote_locations_are_blocked(self):
        outside=self.root/'outside.md';outside.write_text('PRIVATE')
        targets=['../../outside.md',outside.as_uri(),'.env','file://remote-host/share/report.md',
                 'https://example.com/report.md','%2e%2e/%2e%2e/outside.md']
        self.assertTrue(all(v['status']=='blocked' for v in self.resolve(*targets)))
        self.assertIn(self.resolve('file.md:stream')[0]['status'],('invalid','blocked'))

    def test_missing_path_is_not_guessed_by_basename_and_access_denial_is_distinct(self):
        self.assertEqual(self.resolve('missing/aiac-site-report.md')[0]['status'],'missing')
        with patch.object(self.files,'path',side_effect=PermissionError('denied')):
            self.assertEqual(self.resolve('aiac-site-report.md')[0]['status'],'blocked')

    def test_outside_absolute_paths_are_rejected_before_filesystem_resolution(self):
        targets=[(self.root/'outside.md').as_uri()]
        if os.name=='nt':targets.append('\\\\untrusted.invalid\\share\\report.md')
        with patch.object(self.files,'path',side_effect=AssertionError('must not probe outside workspace')) as guard:
            self.assertTrue(all(value['status']=='blocked' for value in self.resolve(*targets)))
            guard.assert_not_called()

    def test_answer_must_exist_and_belong_to_the_chat(self):
        with self.assertRaises(APIError):self.resolve('aiac-site-report.md',message_id=str(uuid4()))
        with self.assertRaises(APIError):self.resolve('aiac-site-report.md',message_id=self.chat['messages'][0]['id'])

    def test_legacy_message_can_use_saved_chat_project_without_creating_another(self):
        other=str(uuid4());self.chat['messages'].append(
            {'id':other,'role':'assistant','content':'legacy file link','status':'complete'})
        self.vault.save(self.chat)
        value=self.resolve('aiac-site-report.md',message_id=other)[0]
        self.assertEqual(value['project_id'],self.second['id'])
        self.assertEqual(len(self.projects.all()),2)

    def test_requests_are_bounded_and_malformed_paths_do_not_escape(self):
        with self.assertRaises(APIError):self.resolve(*(['aiac-site-report.md']*61))
        with self.assertRaises(APIError):self.resolve(123)
        self.assertEqual(self.resolve('%00bad.md')[0]['status'],'invalid')


if __name__=='__main__':unittest.main()
