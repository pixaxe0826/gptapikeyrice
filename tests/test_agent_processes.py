import ctypes
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from agent.store import RunStore
from agent.workspaces import Workspaces
from agent.files import Files
from agent.processes import Processes
from agent.git import Git
from provider import APIError


class ProcessTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory(dir=os.environ.get('GPT_TEST_TMP'));self.base=Path(self.temp.name)
        self.store=RunStore(self.base/'data');self.projects=Workspaces(self.store,self.base/'data',self.base/'app')
        self.project=self.projects.create('프로세스 검사');self.root=Path(self.project['root'])
        self.files=Files(self.store,self.projects);self.processes=Processes(self.store,self.files)
    def tearDown(self):self.processes.close();self.temp.cleanup()
    def run_command(self,args,**options):
        result=self.processes.start(self.project['id'],'test',args,**options)
        while not result['finished']:result=self.processes.poll(result['id'],1)
        return result
    def test_real_stdout_stderr_and_exit_status(self):
        result=self.run_command([sys.executable,'-c',"import sys; print('한글'); print('error',file=sys.stderr); raise SystemExit(3)"])
        self.assertEqual(result['exit_code'],3);self.assertEqual(result['status'],'failed')
        self.assertIn('한글',result['stdout']);self.assertIn('error',result['stderr'])
    @unittest.skipUnless(os.name=='nt','Windows batch quoting')
    def test_batch_path_and_argument_spaces(self):
        script=self.root/'batch directory'/'echo args.cmd';script.parent.mkdir();script.write_text('@echo off\r\necho %~1\r\n',encoding='ascii')
        result=self.run_command([str(script),'argument with spaces'])
        self.assertEqual(result['exit_code'],0);self.assertIn('argument with spaces',result['stdout'])
    def test_environment_keys_removed_and_timeout_recorded(self):
        with patch.dict(os.environ,{'OPENAI_API_KEY':'DO_NOT_FORWARD_THIS_VALUE'}):
            result=self.run_command([sys.executable,'-c',"import os; print('OPENAI_API_KEY' in os.environ)"])
        self.assertIn('False',result['stdout']);self.assertNotIn('DO_NOT_FORWARD',result['stdout'])
        result=self.run_command([sys.executable,'-c','import time; time.sleep(30)'],timeout_seconds=1)
        self.assertEqual(result['status'],'timed_out')
    @staticmethod
    def alive(process_id):
        if os.name=='nt':
            from ctypes import wintypes
            kernel=ctypes.WinDLL('kernel32',use_last_error=True)
            kernel.OpenProcess.argtypes=[wintypes.DWORD,wintypes.BOOL,wintypes.DWORD];kernel.OpenProcess.restype=wintypes.HANDLE
            kernel.WaitForSingleObject.argtypes=[wintypes.HANDLE,wintypes.DWORD];kernel.WaitForSingleObject.restype=wintypes.DWORD
            kernel.CloseHandle.argtypes=[wintypes.HANDLE]
            handle=kernel.OpenProcess(0x100000,False,process_id)
            if not handle:return False
            active=kernel.WaitForSingleObject(handle,0)==258;kernel.CloseHandle(handle);return active
        try:os.kill(process_id,0);return True
        except OSError:return False
    def test_cancel_kills_children_and_preserves_other_run(self):
        code="import subprocess,sys,time,pathlib; p=subprocess.Popen([sys.executable,'-c','import time;time.sleep(60)']); pathlib.Path('child.pid').write_text(str(p.pid)); time.sleep(60)"
        result=self.processes.start(self.project['id'],'cancel-me',[sys.executable,'-c',code],background=True)
        end=time.monotonic()+5
        while not (self.root/'child.pid').exists() and time.monotonic()<end:time.sleep(.02)
        child=int((self.root/'child.pid').read_text());self.assertTrue(self.alive(child))
        other=self.processes.start(self.project['id'],'other',[sys.executable,'-c',"print('other-ok')"],background=True)
        self.processes.cancel_run('cancel-me')
        end=time.monotonic()+5
        while self.alive(child) and time.monotonic()<end:time.sleep(.02)
        self.assertFalse(self.alive(child))
        self.assertEqual(self.processes.poll(other['id'],3)['status'],'completed')


class GitTests(ProcessTests):
    def test_git_status_explains_non_repository_and_hides_internal_probes(self):
        project_id = self.project['id']
        git = Git(self.processes, self.files)
        before = git.status(project_id, 'manual:status')
        self.assertFalse(before['repository'])
        self.assertEqual(before['stderr'], '')
        self.assertEqual(self.processes.list(project_id), [])
        self.assertEqual(git.execute('git_init', {'branch':'main'}, {'id':'manual:init','project_id':project_id})['exit_code'], 0)
        self.run_command(['git','remote','add','origin','https://example.invalid/fixture.git'])
        self.files.write(project_id, 'changes.txt', 'changed')
        after = git.status(project_id, 'manual:status')
        self.assertTrue(after['repository'])
        self.assertEqual(after['branch'], 'main')
        self.assertIsNone(after['head'])
        self.assertEqual(after['remote_names'], ['origin'])
        self.assertIn('?? changes.txt', after['summary'])
        explicit = self.processes.start(project_id, 'manual:explicit', ['git','status','--short','--branch'])
        commands = self.processes.list(project_id)
        self.assertIn(explicit['id'], [command['id'] for command in commands])
        self.assertFalse(any(command['run_id'] == 'manual:status' for command in commands))
        with self.store.connect() as db:
            count = db.execute("SELECT COUNT(*) FROM processes WHERE run_id='manual:status'").fetchone()[0]
        self.assertGreater(count, 0)

    def test_selected_commit_keeps_other_staged_work_and_push_scope_changes(self):
        git=Git(self.processes,self.files);run={'id':'test','project_id':self.project['id']}
        git.execute('git_init',{'branch':'main'},run)
        for key,value in [('user.name','GPT Local Test'),('user.email','test@localhost')]:self.run_command(['git','config','--local',key,value])
        for name in ('a.txt','b.txt'):self.files.write(self.project['id'],name,'original\n')
        git.execute('git_commit',{'paths':['a.txt','b.txt'],'message':'initial'},run)
        (self.root/'a.txt').write_text('chosen\n');(self.root/'b.txt').write_text('keep staged\n');self.run_command(['git','add','b.txt'])
        self.assertEqual(git.execute('git_commit',{'paths':['a.txt'],'message':'chosen only'},run)['exit_code'],0)
        staged=self.run_command(['git','diff','--cached','--name-only']);self.assertEqual(staged['stdout'].strip(),'b.txt')
        committed=self.run_command(['git','show','HEAD:b.txt']);self.assertEqual(committed['stdout'],'original\n')
        self.run_command(['git','remote','add','origin',str(self.base/'one.git')]);args={'remote':'origin','branch':'main'}
        self.assertFalse(git.allow_push(self.project['id'],'test',args));self.assertTrue(git.allow_push(self.project['id'],'test',args,remember=True))
        self.assertTrue(git.allow_push(self.project['id'],'test',args));self.assertFalse(git.allow_push(self.project['id'],'test',dict(args,branch='other')))
        self.run_command(['git','remote','set-url','origin',str(self.base/'two.git')]);self.assertFalse(git.allow_push(self.project['id'],'test',args))

    def test_local_bare_push_clone_pull_and_dirty_preservation(self):
        git=Git(self.processes,self.files)
        bare=self.base/'remote.git'
        setup=self.run_command(['git','init','--bare',str(bare)])
        self.assertEqual(setup['exit_code'],0)
        run={'id':'test','project_id':self.project['id']}
        self.assertEqual(git.execute('git_init',{'branch':'main'},run)['exit_code'],0)
        for key,value in [('user.name','GPT Local Test'),('user.email','test@localhost')]:self.run_command(['git','config','--local',key,value])
        self.files.write(self.project['id'],'main.txt','v1\n')
        self.assertEqual(git.execute('git_commit',{'paths':['main.txt'],'message':'first'},run)['exit_code'],0)
        self.run_command(['git','remote','add','origin',str(bare)])
        head=git.status(self.project['id'],'test')['head']
        self.assertEqual(git.execute('git_push',{'remote':'origin','branch':'main','expected_head':head},run)['exit_code'],0)
        other=self.projects.create('clone');other_run={'id':'other','project_id':other['id']}
        clone=git.execute('git_clone',{'url':str(bare),'directory':'repo'},other_run)
        self.assertEqual(clone['exit_code'],0)
        # Bare HEAD defaults can point at master, so explicitly check out the selected branch.
        checkout=self.processes.start(other['id'],'other',['git','checkout','main'],cwd='repo')
        while not checkout['finished']:checkout=self.processes.poll(checkout['id'],1)
        self.assertEqual(checkout['exit_code'],0)
        (self.root/'main.txt').write_text('v2\n')
        git.execute('git_commit',{'paths':['main.txt'],'message':'second'},run)
        head=git.status(self.project['id'],'test')['head']
        git.execute('git_push',{'remote':'origin','branch':'main','expected_head':head},run)
        self.assertEqual(git.execute('git_pull',{'remote':'origin','branch':'main'},other_run)['exit_code'],0)
        cloned=Path(other['root'])/'repo'/'main.txt';self.assertEqual(cloned.read_text(),'v2\n')
        cloned.write_text('keep my work\n')
        with self.assertRaises(APIError):git.execute('git_pull',{'remote':'origin','branch':'main'},other_run)
        self.assertEqual(cloned.read_text(),'keep my work\n')
        with self.assertRaises(APIError):git.execute('git_push',{'remote':'origin','branch':'main','expected_head':'stale'},run)
