import json
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from agent.store import RunStore
from agent.tools import ToolRouter
from agent import task_worktree
from knowledge import KnowledgeVault
from provider import APIError


class BackendTests(unittest.TestCase):
    def setUp(self):
        temporary=TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        base=Path(temporary.name)
        data=base/'data'
        self.store=RunStore(data)
        self.router=ToolRouter(SimpleNamespace(store=self.store,server=SimpleNamespace(vault=KnowledgeVault(data))),
                               data,base/'app')
        self.addCleanup(self.router.close)
        self.project=self.router.projects.create('Work')
        self.pid=self.project['id']
        self.root=Path(self.project['root'])
        self.run,_=self.store.create('chat','answer','request',{'model':'a','reasoning_effort':'default'},[],self.pid)

    def test_container_prefix_uses_only_project_and_project_network(self):
        self.router.projects.configure(self.pid,{'backend':'container','internet':False})
        (self.root/'sub').mkdir()
        backend=self.router.backends.for_project(self.pid)
        with patch.object(backend,'engine',return_value='/bin/docker'), patch.object(self.router.processes,'start') as start:
            backend.exec(self.pid,self.run['id'],['python','main.py'],cwd='sub')
            prefix=start.call_args.kwargs['executable_prefix']
            self.assertIn('--network',prefix)
            self.assertEqual(prefix[prefix.index('--network')+1],'none')
            self.assertEqual(prefix[prefix.index('--mount')+1],f'type=bind,source={self.root},target=/workspace')
            self.assertIn('/workspace/sub',prefix)
            self.assertNotIn('docker.sock',' '.join(prefix))
            self.assertEqual(start.call_args.args[2],['python','main.py'])
        with patch.object(backend,'engine',return_value=None),self.assertRaises(APIError):
            backend.exec(self.pid,self.run['id'],['python','main.py'])

    def test_hooks_block_before_tool_and_journal_command_evidence(self):
        self.router.projects.configure(self.pid,{'hooks':{
            'pre_tool':[{'tool':'run_command','command':'*blocked*','argv':[sys.executable,'-c','raise SystemExit(9)']}],
            'post_tool':[{'tool':'write_file','argv':[sys.executable,'-c','import sys;print(sys.argv[1])','{path}']}],
            'before_finish':[{'argv':[sys.executable,'-c','print("ready")']}],
        }})
        command={'argv':[sys.executable,'-c','print("blocked")'],'cwd':'.','timeout_seconds':5,'background':False}
        result=self.router.execute('run_command',command,self.run,lambda:False)
        self.assertEqual(result['status'],'blocked')
        self.assertEqual(result['hook']['exit_code'],9)
        result=self.router.execute('write_file',{'path':'new.txt','content':'ok','expected_hash':None},self.run,lambda:False)
        source=self.router.evidence.get(result['hook_evidence'][0]['id'])
        self.assertIn('new.txt',source['snapshot'])
        self.router.execute('finish_answer',{'sections':[{'text':'Finished','kind':'unverified','evidence':[]}]},
                            self.run,lambda:False)
        self.assertIn('before_finish',[e['data']['phase'] for e in self.store.events(self.run['id']) if e['type']=='hook.result'])

    def test_task_worktree_preserves_source_and_returns_branch_diff(self):
        def git(*args):
            return subprocess.check_output(['git',*args],cwd=self.root,stderr=subprocess.DEVNULL)
        git('init','-b','main')
        (self.root/'a.txt').write_text('before\n')
        (self.root/'.env').write_text('private fixture before\n')
        git('add','a.txt','.env')
        git('-c','user.name=Test','-c','user.email=test@example.invalid','commit','-m','Initial commit')
        project, metadata=task_worktree.create(self.router,self.project,'work/test')
        (Path(project['root'])/'a.txt').write_text('after\n')
        (Path(project['root'])/'.env').write_text('private fixture after\n')
        result=task_worktree.result(self.router,dict(self.run,project_id=project['id'],config={'worktree':metadata}))
        self.assertEqual(result['branch'],'work/test')
        self.assertIn('+after',result['diff'])
        self.assertNotIn('private fixture',result['diff'])
        self.assertEqual((self.root/'a.txt').read_text(),'before\n')
