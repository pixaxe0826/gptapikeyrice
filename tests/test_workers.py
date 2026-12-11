"""Delegation fixtures never use a provider account."""
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import threading
import time
from unittest import TestCase
from uuid import uuid4

from app import ChatServer
from agent.store import TERMINAL
from agent.workers import PARENT_NAMES
from provider import APIError


def contract(task='task', seconds=8, turns=6):
    return {'task_key':task,'role':'Reviewer','objective':task,'instructions':'Read notes.txt.',
            'background':'Isolated test.','decisions':[],'read_paths':['notes.txt'],
            'permission_tier':'read_only','write_scope':[],'must_not':['write any file'],
            'done_criteria':['Provide a grounded answer'],'return_hints':'One sentence.',
            'profile':'default','limits':{'max_turns':turns,'timeout_seconds':seconds}}


def report():
    return {'status':'completed','summary':'Reviewed notes.','findings':[],'files_changed':[],
            'checks':[],'artifact_ids':[],'questions':[]}


def response(model,name=None,args=None,text=''):
    ident=uuid4().hex
    calls=[{'type':'function_call','name':name,'call_id':ident,'arguments':json.dumps(args)}] if name else []
    items=calls or [{'type':'message','role':'assistant','content':[{'type':'output_text','text':text}]}]
    return {'id':ident,'items':items,'calls':calls,'text':text,'model':model,
            'usage':{'input_tokens':2,'output_tokens':1,'total_tokens':3}}


class WorkersTests(TestCase):
    def setUp(self):
        self.folder=self.enterContext(TemporaryDirectory())
        self.server=ChatServer(0,Path(self.folder))
        self.addCleanup(self.server.server_close)
        self.manager=self.server.agent
        self.router=self.manager.router
        self.router.organizer.set_enabled(False)
        self.project=self.router.projects.create('Disposable workers')['id']
        self.router.files.write(self.project,'notes.txt','A project fact.\n')

    def start(self,prompt='Parent instructions must not be inherited.',enabled=True,**options):
        return self.manager.create_headless({'project':self.project,'prompt':prompt,
                    'worker_options':{'enabled':enabled,**options}})['id']

    def eventually(self, action, seconds=12):
        deadline=time.monotonic()+seconds
        while time.monotonic()<deadline:
            outcome=action()
            if outcome:return outcome
            time.sleep(.03)
        self.fail('Expected a state transition before the deadline.')

    def finish(self, identifier):
        self.eventually(lambda:self.manager.store.get(identifier)['status'] in TERMINAL)
        return self.manager.store.get(identifier)

    def batches(self,history):
        return [json.loads(item['content'].split('\n',1)[1]) for item in history
                if isinstance(item.get('content'),str) and item['content'].startswith('[Harness worker batch.')]

    def test_four_worker_batch_parks_parent_and_preserves_tools(self):
        barrier=threading.Barrier(4)
        captured=[]
        before=[]
        def generate(history,config,tools,*unused,purpose):
            model=config['model']
            if purpose=='subagent':
                captured.append((history,{item.get('name') for item in tools}))
                barrier.wait(5)
                return response(model,'report_result',report())
            before.append(tools)
            if not self.batches(history):
                return response(model,'spawn_tasks',{'tasks':[contract(str(i)) for i in range(4)]})
            return response(model,text='Integrated the four results.')
        self.manager.transport.generate=generate
        identifier=self.start()
        done=self.finish(identifier)
        self.assertEqual(done['status'],'completed',done['note'])
        self.assertEqual(before[0],before[1])
        self.assertEqual(len(self.batches(done['history'])),1)
        self.assertEqual(len(self.batches(done['history'])[0]['results']),4)
        self.assertEqual(len(captured),4)
        for history,names in captured:
            self.assertFalse(names&PARENT_NAMES)
            self.assertNotIn('run_command',names)
            self.assertNotIn('Parent instructions must not be inherited.',str(history))
        self.assertEqual(self.manager.store.latest(done['chat_id'])['id'],identifier)
        self.assertEqual(sum(event['type']=='run.waiting_children' for event in self.manager.store.events(identifier)),1)

    def test_validation_retry_and_timeout_are_delivered_together(self):
        attempts=[]
        def generate(history,config,tools,_instructions,_delta,cancelled,_set_upstream,purpose):
            model=config['model']
            if purpose=='subagent':
                if config['prompt']=='slow':
                    while not cancelled():time.sleep(.025)
                    from agent.transport import Cancelled
                    raise Cancelled()
                attempts.append(1)
                return response(model,'report_result',{})
            if not self.batches(history):
                return response(model,'spawn_tasks',{'tasks':[contract('slow',seconds=1),contract('invalid')]})
            return response(model,text='Both outcomes received.')
        self.manager.transport.generate=generate
        parent=self.finish(self.start())
        self.assertEqual(parent['status'],'completed',parent['note'])
        self.assertEqual(len(attempts),3)
        batches=self.batches(parent['history'])
        self.assertEqual(len(batches),1)
        by_key={item['task_key']:item['envelope'] for item in batches[0]['results']}
        self.assertIn('timed out',by_key['slow']['summary'])
        self.assertIn('malformed',by_key['invalid']['summary'])

    def test_opt_in_contract_and_permission_enforcement(self):
        seen=[]
        def generate(history,config,tools,*unused,purpose):
            seen.extend(item.get('name') for item in tools)
            return response(config['model'],text='Done.')
        self.manager.transport.generate=generate
        parent=self.finish(self.start(enabled=False))
        self.assertFalse(set(seen)&PARENT_NAMES)
        with self.assertRaises(APIError):
            self.router.execute('spawn_tasks',{'tasks':[contract()]},parent,lambda:False)
        parent['config']['workers']['enabled']=True
        with self.assertRaisesRegex(APIError,'role'):
            invalid=contract()
            del invalid['role']
            self.manager.workers.spawn(parent,[invalid])
        self.assertEqual(self.manager.workers.children(parent['id']),[])

    def test_delivery_retry_after_restart_is_idempotent(self):
        def generate(history,config,tools,*unused,purpose):
            if purpose=='subagent':
                return response(config['model'],'report_result',report())
            if not self.batches(history):
                return response(config['model'],'spawn_tasks',{'tasks':[contract()]})
            return response(config['model'],text='Applied the result once.')
        self.manager.transport.generate=generate
        from unittest.mock import patch
        with patch.object(self.manager.workers,'deliver',side_effect=OSError('interrupted delivery')):
            run_id=self.start()
            def pending():
                with self.manager.store.connect() as db:
                    return db.execute("SELECT 1 FROM outbox WHERE kind='worker_batch'").fetchone()
            self.eventually(pending)
            self.manager.stopping.set()
            self.manager.queues.join()
            self.manager.router.close()
            self.manager.owner.close()
        # A new process must drain the committed outbox and resume the parked parent.
        from types import SimpleNamespace
        transport=SimpleNamespace(generate=generate)
        with patch('agent.runner.ProviderTransport',return_value=transport), patch('agent.runner.ResponsesTransport',return_value=transport):
            recovered=ChatServer(0,Path(self.folder))
        self.addCleanup(recovered.server_close)
        self.manager=recovered.agent
        parent=self.finish(run_id)
        self.assertEqual(parent['status'],'completed',parent['note'])
        batch=self.batches(parent['history'])[0]
        self.assertIsNone(self.manager.workers.deliver(f"worker-batch:{run_id}:{batch['round']}",batch))
        self.assertEqual(len(self.batches(self.manager.store.get(run_id)['history'])),1)

    def test_cancel_parent_stops_child_and_denies_child_delegation(self):
        worker_entered=threading.Event()
        def generate(history,config,tools,_instructions,_delta,cancelled,_upstream,purpose):
            if purpose=='subagent':
                worker_entered.set()
                while not cancelled():time.sleep(.025)
                from agent.transport import Cancelled
                raise Cancelled()
            return response(config['model'],'spawn_tasks',{'tasks':[contract()]})
        self.manager.transport.generate=generate
        identifier=self.start()
        self.assertTrue(worker_entered.wait(5))
        self.eventually(lambda:self.manager.store.get(identifier)['status']=='waiting_children')
        child=self.manager.workers.children(identifier)[0]
        with self.assertRaises(APIError):self.router.execute('spawn_tasks',{'tasks':[contract()]},child,lambda:False)
        with self.assertRaises(APIError):self.router.execute('write_file',{'path':'notes.txt','content':'change','expected_hash':''},child,lambda:False)
        self.manager.cancel(identifier)
        self.assertEqual(self.finish(identifier)['status'],'cancelled')
        self.assertEqual(self.finish(child['id'])['status'],'cancelled')
        self.assertEqual(self.router.files.read(self.project,'notes.txt')['content'],'A project fact.\n')

    def test_missing_report_and_unattended_denial_are_journaled(self):
        self.router.projects.configure(self.project,{'permission_rules':[{'tool':'read_file','decision':'ask'}]})
        def generate(history,config,tools,*unused,purpose):
            model=config['model']
            if purpose=='subagent':
                if any(item.get('type')=='function_call_output' for item in history):
                    return response(model,text='No report tool called.')
                return response(model,'read_file',{'path':'notes.txt','offset':1,'limit':2})
            if not self.batches(history):
                return response(model,'spawn_tasks',{'tasks':[contract(turns=2)]})
            return response(model,text='Received the partial result.')
        self.manager.transport.generate=generate
        parent=self.finish(self.start())
        result=self.batches(parent['history'])[0]['results'][0]['envelope']
        self.assertEqual(result['status'],'partial')
        self.assertIn('unattended',str(result['checks']))

    def test_compaction_retains_task_ledger_and_result_lookup(self):
        observed=[]
        original=self.router.compact

        def compact(history, run, manager):
            if run['step']==3:
                return [item for item in history
                        if not str(item.get('content','')).startswith('[Harness worker batch.')]
            return original(history,run,manager)

        def generate(history,config,tools,*unused,purpose):
            model=config['model']
            if purpose=='subagent':
                return response(model,'report_result',report())
            observed.append(history[:])
            if len(observed)==1:
                return response(model,'spawn_tasks',{'tasks':[contract()]})
            if len(observed)==2:
                return response(model,'list_tasks',{})
            return response(model,text='Kept the task ledger.')

        self.router.compact=compact
        self.manager.transport.generate=generate
        parent=self.finish(self.start())
        self.assertEqual(parent['status'],'completed',parent['note'])
        self.assertFalse(self.batches(observed[2]))
        child=self.manager.workers.children(parent['id'])[0]
        artifact=f"{child['id']}:{child['generation']}"
        self.assertIn(artifact,str(observed[2]))
        self.assertEqual(self.manager.workers.call(parent,'read_task_artifact',
                        {'task_key':child['task_key'],'artifact_id':artifact})['envelope'],report())

    def test_file_discovery_dispatch_for_parent_and_worker(self):
        glob = {'path':'.','glob':'*.txt','limit':10}
        find = {**glob,'pattern':'project fact','context':0}
        for delegated in (False,True):
            with self.subTest(delegated=delegated):
                def generate(history, config, tools, *unused, purpose):
                    if delegated and purpose!='subagent':
                        if self.batches(history):
                            return response(config['model'],text='Reviewed the worker result.')
                        return response(config['model'],'spawn_tasks',{'tasks':[contract()]})
                    calls = {item['name'] for item in history if item.get('type')=='function_call'}
                    if 'glob_files' not in calls:
                        return response(config['model'],'glob_files',glob)
                    if 'search_files' not in calls:
                        return response(config['model'],'search_files',find)
                    outputs = [json.loads(item['output']) for item in history if item.get('type')=='function_call_output']
                    self.assertEqual(outputs[0]['paths'],['notes.txt'])
                    self.assertEqual(outputs[1]['matches'][0]['lines'],['A project fact.'])
                    if delegated:
                        return response(config['model'],'report_result',report())
                    return response(config['model'],text='Found the project fact.')

                self.manager.transport.generate=generate
                parent=self.finish(self.start(enabled=delegated))
                self.assertEqual(parent['status'],'completed',parent['note'])
                if delegated:
                    child,=self.manager.workers.children(parent['id'])
                    self.assertEqual(child['envelope'],report(),child['note'])

    def test_unexpected_failures_journal_only_the_exception_class(self):
        from scripts.benchmark_workers import counts

        marker='synthetic exception text to keep private'
        for delegated in (False,True):
            with self.subTest(delegated=delegated):
                def generate(history, config, tools, *unused, purpose):
                    if purpose=='subagent' or not delegated:
                        raise RuntimeError(marker)
                    if self.batches(history):
                        return response(config['model'],text='Received the failure.')
                    return response(config['model'],'spawn_tasks',{'tasks':[contract()]})

                self.manager.transport.generate=generate
                parent=self.finish(self.start(enabled=delegated))
                if delegated:
                    self.assertEqual(parent['status'],'completed',parent['note'])
                    failed,=self.manager.workers.children(parent['id'])
                else:
                    failed=parent
                self.assertEqual(failed['status'],'failed')
                events=self.manager.store.events(failed['id'])
                self.assertEqual([event['data'] for event in events if event['type']=='run.internal_error'],
                                 [{'exception_class':'RuntimeError'}])
                row=counts(self.manager,failed)
                self.assertEqual(row['note'],failed['note'])
                self.assertTrue(row['note'])
                self.assertEqual(row['exception_class'],'RuntimeError')
                self.assertNotIn(marker,json.dumps([events,failed['note'],row]))
