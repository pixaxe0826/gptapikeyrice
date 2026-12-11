"""Verify write scopes, isolated commits, parent integration and cleanup."""
from pathlib import Path
import subprocess
from time import sleep
from unittest import TestCase
from uuid import uuid4

from agent.files import digest
from agent.policy import PermissionDenied
from agent.transport import Cancelled
import test_workers as fixtures


def write_contract(task, *paths):
    return fixtures.contract(task,seconds=30,turns=8) | {
        'permission_tier':'write', 'write_scope':list(paths), 'read_paths':list(paths),
        'instructions':'Update the specified files and commit.',
        'must_not':['Change files outside the write scope'],
    }


class WriteWorkerTests(TestCase):
    setUp=fixtures.WorkersTests.setUp
    eventually=fixtures.WorkersTests.eventually
    finish=fixtures.WorkersTests.finish
    batches=fixtures.WorkersTests.batches

    def setUpGit(self):
        self.root=Path(self.router.projects.get(self.project)['root'])
        self.git('init','-q')
        for name in ('shipping.txt','discount.txt'):
            (self.root/name).write_text('old\n')
        self.git('add','.')
        self.git('-c','user.name=Fixture','-c','user.email=fixture@example.invalid','commit','-qm','Fixtures')
        self.branches=self.manager.workers.branches
        self.router.projects.configure(self.project,{'workers':{'write_enabled':True}})

    def git(self,*args,check=True):
        return subprocess.run(['git','-C',str(self.root),*args],check=check,capture_output=True)

    def parent(self, enabled=True):
        config={'model':'fake', 'reasoning_effort':'default', 'mode':'act',
                'workers':{'enabled':True,'write_enabled':enabled,'concurrency':4,
                           'default':{'model':'fake','reasoning_effort':'default'}}}
        parent,_=self.manager.store.create(str(uuid4()),str(uuid4()),str(uuid4()),config,[],self.project)
        return parent

    def test_requires_opt_in_and_rejects_overlaps_before_checkout(self):
        self.setUpGit()
        with self.assertRaises(PermissionDenied):
            self.manager.workers.spawn(self.parent(False),[write_contract('off','shipping.txt')])
        parent=self.parent()
        for tasks in ([write_contract('one','subdir'),write_contract('two','subdir/file.txt')],
                      [write_contract('one','shipping.txt'),write_contract('two','SHIPPING.TXT')],
                      [write_contract('traverse','subdir/../shipping.txt')]):
            with self.assertRaises(PermissionDenied):
                self.manager.workers.spawn(parent,tasks)
        self.assertEqual(self.manager.workers.children(parent['id']),[])
        self.assertNotIn(b'gpt-local/worker-',self.git('worktree','list','--porcelain').stdout)

    def completed_worker(self, parent, first_path, *other_paths):
        paths=(first_path,*other_paths)
        def generate(history,config,tools,*unused,purpose):
            model=config['model']
            calls=[item for item in history if item.get('type')=='function_call']
            if not calls:
                return fixtures.response(model,'write_file',{'path':'out-of-scope.txt','content':'no','expected_hash':None})
            if len(calls) <= len(paths):
                path=paths[len(calls)-1]
                return fixtures.response(model,'apply_patch',{'path':path,'expected_hash':digest(b'old\n'),
                      'edits':[{'old_text':'old','new_text':'updated'}]})
            if len(calls)==len(paths)+1:
                return fixtures.response(model,'git_commit',{'paths':list(paths),'message':'Update fixture'})
            envelope = fixtures.report() | {'files_changed':list(paths)}
            return fixtures.response(model,'report_result',envelope)
        self.manager.transport.generate=generate
        identifier=self.manager.workers.spawn(parent,[write_contract('edit',*paths)])['accepted'][0]['id']
        child=self.finish(identifier)
        self.assertEqual(child['status'],'completed', child['envelope'])
        results=[e['data'] for e in self.manager.store.events(identifier) if e['type']=='tool.result']
        self.assertEqual(results[0]['status'],'failed')
        self.assertIn('쓰기 범위',results[0]['result']['error'])
        return child

    def test_conflicts_leave_all_files_alone_and_commit_integrates_once(self):
        self.setUpGit()
        parent=self.parent()
        child=self.completed_worker(parent,'shipping.txt','discount.txt')
        private=Path(self.router.projects.get(child['project_id'])['root'])
        self.assertFalse(self.router.projects.get(child['project_id'])['listed'])
        self.assertFalse((private/'out-of-scope.txt').exists())
        self.assertEqual((self.root/'shipping.txt').read_text(),'old\n')
        (self.root/'discount.txt').write_text('concurrent\n')
        conflict=self.branches.integrate(parent,child)
        self.assertEqual(conflict['conflicts'],['discount.txt'])
        self.assertEqual((self.root/'shipping.txt').read_text(),'old\n')
        self.assertEqual((self.root/'discount.txt').read_text(),'concurrent\n')
        (self.root/'discount.txt').write_text('old\n')
        applied=self.branches.integrate(parent,child)
        self.assertEqual(set(applied['paths']),{'shipping.txt','discount.txt'})
        self.assertEqual((self.root/'shipping.txt').read_text(),'updated\n')
        self.assertEqual((self.root/'discount.txt').read_text(),'updated\n')
        self.assertTrue(self.branches.integrate(parent,child)['already_integrated'])
        self.assertFalse(private.exists())
        self.assertNotIn(b'gpt-local/worker-',self.git('worktree','list','--porcelain').stdout)
        self.assertEqual(self.git('rev-list','--count','HEAD').stdout.strip(),b'1')
        self.manager.store.transition(parent['id'],'completed')
        checkpoint=self.router.checkpoints.preview(parent['id'])
        self.assertTrue(checkpoint['can_restore'])
        self.router.checkpoints.restore(parent['id'],checkpoint['preview_token'])
        self.assertEqual((self.root/'shipping.txt').read_text(),'old\n')
        self.assertEqual((self.root/'discount.txt').read_text(),'old\n')

    def test_cancel_removes_worktree_and_branch(self):
        self.setUpGit()
        parent=self.parent()
        def generate(_history,_config,tools,_instructions,_delta,cancelled,_upstream,*,purpose):
            self.assertTrue({'write_file','apply_patch','git_commit'}<={tool.get('name') for tool in tools})
            self.assertNotIn('run_command',{tool.get('name') for tool in tools})
            while not cancelled():
                sleep(.025)
            raise Cancelled()
        self.manager.transport.generate=generate
        identifier=self.manager.workers.spawn(parent,[write_contract('edit','shipping.txt')])['accepted'][0]['id']
        self.eventually(lambda:self.manager.store.get(identifier)['status']=='running')
        branch=self.branches.metadata(identifier)['branch']
        private=Path(self.router.projects.get(identifier)['root'])
        self.assertTrue(private.is_dir())
        self.manager.cancel(identifier)
        self.assertEqual(self.manager.store.get(identifier)['status'],'cancelled')
        self.assertFalse(private.exists())
        self.assertNotEqual(self.git('show-ref','--verify','--quiet','refs/heads/'+branch,check=False).returncode,0)

    def test_parent_applies_branch_then_passes_completion_check(self):
        import sys

        self.setUpGit()
        self.router.projects.configure(self.project, {'check_command':[
            sys.executable,'-c',"from pathlib import Path; assert Path('shipping.txt').read_text() == 'updated\\n'"]})
        task = write_contract('shipping','shipping.txt')
        def generate(history,config,tools,*unused,purpose):
            names = [item['name'] for item in history if item.get('type')=='function_call']
            model = config['model']
            if purpose=='subagent':
                if 'apply_patch' not in names:
                    return fixtures.response(model,'apply_patch',{'path':'shipping.txt',
                      'expected_hash':digest(b'old\n'),'edits':[{'old_text':'old','new_text':'updated'}]})
                if 'git_commit' not in names:
                    return fixtures.response(model,'git_commit',{'paths':['shipping.txt'],'message':'Update shipping'})
                return fixtures.response(model,'report_result',fixtures.report() | {'files_changed':['shipping.txt']})
            if 'spawn_tasks' not in names:
                return fixtures.response(model,'spawn_tasks',{'tasks':[task]})
            if 'apply_worker_branch' not in names:
                self.assertTrue(self.batches(history))
                self.assertEqual((self.root/'shipping.txt').read_text(),'old\n')
                return fixtures.response(model,'apply_worker_branch',{'task_key':'shipping'})
            if 'run_project_check' not in names and 'Run run_project_check successfully' in str(history):
                return fixtures.response(model,'run_project_check',{})
            return fixtures.response(model,text='Complete.')

        self.manager.transport.generate=generate
        identifier=self.manager.create_headless({'project':self.project,'prompt':'Update shipping',
                                                  'worker_options':{'enabled':True}})['id']
        parent=self.finish(identifier)
        self.assertEqual(parent['status'],'completed',parent['note'])
        self.assertEqual((self.root/'shipping.txt').read_text(),'updated\n')
        self.assertIsNone(self.router.checks.blocked(parent))
        tools=[e['data']['name'] for e in self.manager.store.events(identifier) if e['type']=='tool.result']
        self.assertEqual(tools,['spawn_tasks','apply_worker_branch','run_project_check'])
