"""Small provider capability checks triggered by explicit profile changes."""
from queue import Empty, Queue
import json
from threading import Lock, Thread

from config import provider_for
from .store import now
from .workers import REPORT, REPORT_TOOL, STR, obj, tool, validate_tool

READ_SCHEMA = obj(path=STR)
READ_TOOL = tool('read_fixture','Read the fixed synthetic check fixture.',READ_SCHEMA)


def probe(transport, model, effort, record=None):
    config={'model':model,'provider':provider_for(model),'reasoning_effort':effort,'max_output_tokens':2048}
    history=[{'role':'user','content':'Call read_fixture with path exactly "fixture.txt". Do not return plain text.'}]
    passed=0
    for name,schema,tools in (('read_fixture',READ_SCHEMA,[READ_TOOL]),('report_result',REPORT,[REPORT_TOOL])):
        try:
            result=transport.generate(history,config,tools,'This is a scripted capability test. Use only the offered tool.',
                                      lambda _:None,lambda:False,lambda _:None,purpose='subagent.model_check')
            if record:
                record(result)
            call,=result['calls']
            if call['name']!=name:
                continue
            args=json.loads(call['arguments'])
            validate_tool(schema,args)
            if name=='read_fixture' and args['path']!='fixture.txt':
                continue
            if name=='report_result' and (args['status']!='completed' or not args['summary'].strip()):
                continue
            passed+=1
            history.extend(result['items'])
            history.append({'type':'function_call_output','call_id':call['call_id'],'output':'{"token":"fixture-ok"}'})
        except Exception:
            pass
        history.append({'role':'user','content':'Call report_result with status completed, summary "fixture-ok", and empty arrays for the other fields.'})
    return {'model':model,'reasoning_effort':effort,'passed':passed,'total':2,'rate':passed/2,'status':'completed'}


class WorkerChecks:
    def __init__(self, manager):
        self.manager=manager
        self.lock=Lock()
        self.pending=set()
        self.queue=Queue()
        self.thread=None
        with manager.store.connect() as db:
            db.execute('''CREATE TABLE IF NOT EXISTS worker_profile_checks(
                model TEXT, effort TEXT, passed INTEGER, checked_at TEXT, PRIMARY KEY(model,effort))''')

    def results(self, profiles):
        results={}
        for name,profile in profiles.items():
            model,effort=profile['model'],profile['reasoning_effort']
            with self.lock:
                pending=(model,effort) in self.pending
            with self.manager.store.connect() as db:
                row=db.execute('SELECT passed,checked_at FROM worker_profile_checks WHERE model=? AND effort=?',(model,effort)).fetchone()
            results[name]={'model':model,'reasoning_effort':effort,'total':2,'status':'pending' if pending else
                           'completed' if row else 'unchecked','passed':row[0] if row else None,
                           'rate':row[0]/2 if row else None,'checked_at':row[1] if row else None}
        return results

    def schedule(self, profile):
        model,effort=profile['model'],profile['reasoning_effort']
        identifier=(model,effort)
        with self.lock:
            if identifier in self.pending:
                return
            self.pending.add(identifier)
            if self.thread is None:
                self.thread=Thread(target=self._consume,name='worker-profile-check',daemon=True)
                self.thread.start()
        self.queue.put(identifier)

    def _consume(self):
        while not self.manager.stopping.is_set():
            try:
                item=self.queue.get(timeout=.5)
            except Empty:
                continue
            self._run(*item)

    def _run(self,model,effort):
        try:
            usage=getattr(self.manager.server,'usage',None)
            def record(response):
                if usage:
                    usage.record('profile:'+response['id'],model,response.get('usage',{}),'subagent.model_check')
            result=probe(self.manager.transport,model,effort,record)
            if self.manager.stopping.is_set():return
            with self.manager.store.connect() as db:
                db.execute('INSERT OR REPLACE INTO worker_profile_checks VALUES(?,?,?,?)',
                           (model,effort,result['passed'],now()))
        finally:
            with self.lock:self.pending.discard((model,effort))
