from pathlib import Path
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from agent.github import GitHub
from agent.processes import Processes, environment
from agent.files import Files
from agent.store import RunStore
from agent.workspaces import Workspaces
from provider import APIError


TOKEN='github_pat_disposable_test_only_123456789'


class GitHubTests(unittest.TestCase):
    def service(self,directory):
        marker=Path(directory)/'marker';marker.touch()
        saved=[]
        return GitHub(SimpleNamespace(path=marker,load=lambda:TOKEN,save=saved.append)),saved

    def test_validate_profile_and_merge_expected_head(self):
        with tempfile.TemporaryDirectory() as temporary:
            github,saved=self.service(temporary)
            with patch('agent.github.github_request',side_effect=[
                {'login':'owner'},[{'full_name':'owner/repo','private':True}],{'merged':True},
            ]) as request:
                self.assertEqual(github.save(TOKEN)['repos'][0]['full_name'],'owner/repo')
                self.assertEqual(saved,[TOKEN])
                result=github.execute('github_merge_pr',{'repo':'owner/repo','number':3,'method':'rebase','expected_head':'a'*40})
                self.assertTrue(result['data']['merged'])
                self.assertEqual(request.call_args.args[1:],('PUT','/repos/owner/repo/pulls/3/merge'))
                self.assertEqual(request.call_args.kwargs['body'],{'merge_method':'rebase','sha':'a'*40})
                with self.assertRaises(APIError):
                    github.execute('github_read_file',{'repo':'owner/repo','path':'config/.env','ref':'main'})

    def test_git_credential_is_host_scoped_and_raw_command_logs_are_redacted(self):
        with tempfile.TemporaryDirectory() as temporary:
            github,_=self.service(temporary)
            config=github.credential_env('https://github.com/owner/repo.git')
            self.assertEqual(github.credential_env('https://github.com.example.invalid/owner/repo.git'),{})
            self.assertEqual(github.credential_env('ssh://git@github.com/owner/repo.git'),{})
            output=subprocess.check_output(['git','credential','fill'],
                input=b'protocol=https\nhost=github.com\n\n',env=environment() | config)
            self.assertIn(TOKEN.encode(),output)
            data=Path(temporary)/'data';store=RunStore(data);projects=Workspaces(store,data,data/'app')
            project=projects.create()
            processes=Processes(store,Files(store,projects))
            try:
                code="import os,sys;sys.stdout.write('a'*8170+os.environ['GPT_LOCAL_GITHUB_CREDENTIAL']+'tail')"
                result=processes.start(project['id'],'test',[sys.executable,'-c',code],credential_env=config)
                raw=(processes.logs/(result['id']+'.out.log')).read_bytes()
                self.assertNotIn(TOKEN.encode(),raw)
                self.assertIn(b'[REDACTED_GIT_TOKEN]tail',raw)
            finally:
                processes.close()
