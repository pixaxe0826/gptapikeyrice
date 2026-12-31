"""Durable run journal. Provider items never leave the server API."""
from contextlib import contextmanager
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import sqlite3
from uuid import uuid4

from provider import APIError, TOKEN_FIELDS, cache_counts

TERMINAL = {'completed', 'failed', 'cancelled', 'recovery_required', 'budget_exhausted'}


class OwnerLock:
    def __init__(self,directory):
        self.stream=(Path(directory)/'runner.lock').open('a+b')
        if self.stream.tell()==0:self.stream.write(b'0');self.stream.flush()
        self.stream.seek(0)
        try:
            if os.name=='nt':
                import msvcrt
                msvcrt.locking(self.stream.fileno(),msvcrt.LK_NBLCK,1)
            else:
                import fcntl
                fcntl.flock(self.stream,fcntl.LOCK_EX|fcntl.LOCK_NB)
        except OSError:
            self.stream.close()
            raise APIError('같은 데이터 폴더를 사용하는 실행기가 이미 실행 중입니다.',409) from None
    def close(self):
        if self.stream.closed:return
        self.stream.seek(0)
        if os.name=='nt':
            import msvcrt
            msvcrt.locking(self.stream.fileno(),msvcrt.LK_UNLCK,1)
        else:
            import fcntl
            fcntl.flock(self.stream,fcntl.LOCK_UN)
        self.stream.close()


def now():
    return datetime.now(timezone.utc).isoformat()


def encode(value):
    return json.dumps(value, ensure_ascii=False, separators=(',', ':'))


class RunStore:
    def __init__(self, data_dir):
        self.on_transition = None
        self.directory = Path(data_dir) / 'agent'
        self.directory.mkdir(parents=True, exist_ok=True)
        self.path = self.directory / 'agent.sqlite3'
        with self.connect() as db:
            db.executescript('''
                CREATE TABLE IF NOT EXISTS meta(key TEXT PRIMARY KEY,value TEXT NOT NULL);
                INSERT OR IGNORE INTO meta VALUES('schema_version','1');
                CREATE TABLE IF NOT EXISTS runs(
                    id TEXT PRIMARY KEY, chat_id TEXT NOT NULL, answer_id TEXT NOT NULL,
                    request_id TEXT UNIQUE NOT NULL, project_id TEXT,
                    status TEXT NOT NULL, config TEXT NOT NULL, history TEXT NOT NULL,
                    content TEXT NOT NULL DEFAULT '', note TEXT NOT NULL DEFAULT '',
                    created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
                    step INTEGER NOT NULL DEFAULT 0,cancel_requested INTEGER NOT NULL DEFAULT 0);
                CREATE INDEX IF NOT EXISTS runs_chat ON runs(chat_id,created_at);
                CREATE TABLE IF NOT EXISTS events(
                    run_id TEXT NOT NULL,seq INTEGER NOT NULL,type TEXT NOT NULL,
                    payload TEXT NOT NULL,created_at TEXT NOT NULL,
                    PRIMARY KEY(run_id,seq));
                CREATE TABLE IF NOT EXISTS response_items(
                    run_id TEXT,step INTEGER,ordinal INTEGER,item TEXT NOT NULL,
                    PRIMARY KEY(run_id,step,ordinal));
                CREATE TABLE IF NOT EXISTS tool_calls(
                    run_id TEXT,step INTEGER,call_id TEXT,name TEXT,args TEXT,
                    status TEXT NOT NULL,result TEXT,
                    PRIMARY KEY(run_id,step,call_id));
                CREATE TABLE IF NOT EXISTS receipts(
                    id TEXT PRIMARY KEY,run_id TEXT,step INTEGER,purpose TEXT,
                    model TEXT,usage TEXT,created_at TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS outbox(
                    id TEXT PRIMARY KEY,kind TEXT NOT NULL,payload TEXT NOT NULL,
                    created_at TEXT NOT NULL,last_error TEXT NOT NULL DEFAULT '');
                CREATE TABLE IF NOT EXISTS projects(
                    id TEXT PRIMARY KEY,name TEXT NOT NULL,root TEXT NOT NULL,
                    config TEXT NOT NULL,created_at TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS approvals(
                    id TEXT PRIMARY KEY,run_id TEXT NOT NULL,tool TEXT NOT NULL,
                    args TEXT NOT NULL,args_hash TEXT NOT NULL,status TEXT NOT NULL,
                    created_at TEXT NOT NULL);
            ''')
            db.execute('BEGIN IMMEDIATE')
            fields = {row['name'] for row in db.execute('PRAGMA table_info(runs)')}
            migration = (
                ('parent_run_id', 'TEXT'), ('depth', 'INTEGER NOT NULL DEFAULT 0'),
                ('task_key', 'TEXT'), ('profile', 'TEXT'), ('permission_tier', 'TEXT'),
                ('contract', 'TEXT'), ('envelope', 'TEXT'),
                ('generation', 'INTEGER NOT NULL DEFAULT 0'), ('deadline', 'REAL'),
            )
            for name, column_type in migration:
                if name not in fields:
                    db.execute(f'ALTER TABLE runs ADD COLUMN {name} {column_type}')
            db.execute('CREATE UNIQUE INDEX IF NOT EXISTS runs_task ON runs(parent_run_id, task_key)')
            db.execute("UPDATE meta SET value='2' WHERE key='schema_version'")
            db.commit()
            from .chronology import DDL
            db.executescript(DDL)
            from .persistent import DDL as PERSISTENT_DDL
            db.executescript(PERSISTENT_DDL)
            db.executescript('''
                CREATE TABLE IF NOT EXISTS chat_compactions(
                    id TEXT PRIMARY KEY,
                    chat_id TEXT NOT NULL,
                    summary TEXT NOT NULL,
                    focus TEXT NOT NULL DEFAULT '',
                    before_tokens INTEGER NOT NULL DEFAULT 0,
                    after_tokens INTEGER NOT NULL DEFAULT 0,
                    cutoff_message_id TEXT,
                    retained_count INTEGER NOT NULL DEFAULT 0,
                    model TEXT NOT NULL DEFAULT '',
                    created_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS chat_compactions_chat ON chat_compactions(chat_id, created_at);
                CREATE TABLE IF NOT EXISTS user_questions(
                    id TEXT PRIMARY KEY,
                    run_id TEXT NOT NULL,
                    title TEXT NOT NULL DEFAULT '',
                    questions TEXT NOT NULL,
                    status TEXT NOT NULL,
                    answers TEXT,
                    created_at TEXT NOT NULL,
                    answered_at TEXT
                );
                CREATE INDEX IF NOT EXISTS user_questions_run ON user_questions(run_id, created_at);
                CREATE TABLE IF NOT EXISTS rich_artifacts(
                    id TEXT PRIMARY KEY,
                    chat_id TEXT,
                    project_id TEXT,
                    run_id TEXT,
                    title TEXT NOT NULL,
                    kind TEXT NOT NULL,
                    language TEXT NOT NULL DEFAULT '',
                    current_version INTEGER NOT NULL DEFAULT 1,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS rich_artifacts_chat ON rich_artifacts(chat_id, updated_at);
                CREATE INDEX IF NOT EXISTS rich_artifacts_project ON rich_artifacts(project_id, updated_at);
                CREATE TABLE IF NOT EXISTS rich_artifact_versions(
                    artifact_id TEXT NOT NULL,
                    version INTEGER NOT NULL,
                    content TEXT NOT NULL,
                    note TEXT NOT NULL DEFAULT '',
                    created_at TEXT NOT NULL,
                    PRIMARY KEY(artifact_id, version)
                );
                CREATE TABLE IF NOT EXISTS automations(
                    id TEXT PRIMARY KEY,
                    name TEXT NOT NULL,
                    prompt TEXT NOT NULL,
                    project_id TEXT,
                    cron_expr TEXT NOT NULL,
                    timezone TEXT NOT NULL DEFAULT 'local',
                    mode TEXT NOT NULL DEFAULT 'act',
                    model TEXT NOT NULL DEFAULT '',
                    reasoning_effort TEXT NOT NULL DEFAULT 'default',
                    persistent INTEGER NOT NULL DEFAULT 0,
                    max_cost_usd REAL,
                    enabled INTEGER NOT NULL DEFAULT 1,
                    notify_webhook INTEGER NOT NULL DEFAULT 1,
                    next_run_at TEXT,
                    last_run_at TEXT,
                    last_status TEXT NOT NULL DEFAULT '',
                    last_chat_id TEXT,
                    last_run_id TEXT,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS automation_runs(
                    id TEXT PRIMARY KEY,
                    automation_id TEXT NOT NULL,
                    chat_id TEXT,
                    run_id TEXT,
                    status TEXT NOT NULL,
                    trigger TEXT NOT NULL,
                    error TEXT NOT NULL DEFAULT '',
                    started_at TEXT NOT NULL,
                    finished_at TEXT
                );
                CREATE INDEX IF NOT EXISTS automation_runs_auto ON automation_runs(automation_id, started_at);
            ''')

    @contextmanager
    def connect(self):
        db = sqlite3.connect(self.path, timeout=15)
        db.row_factory = sqlite3.Row
        db.execute('PRAGMA journal_mode=WAL')
        db.execute('PRAGMA busy_timeout=15000')
        try:
            with db:
                yield db
        finally:
            db.close()

    @staticmethod
    def _event(db, run_id, kind, value):
        seq = db.execute('SELECT COALESCE(MAX(seq),0)+1 FROM events WHERE run_id=?', (run_id,)).fetchone()[0]
        db.execute('INSERT INTO events VALUES(?,?,?,?,?)', (run_id, seq, kind, encode(value), now()))
        return seq

    def create(self, chat_id, answer_id, request_id, config, history, project_id=None):
        with self.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            old = db.execute('SELECT * FROM runs WHERE request_id=?', (request_id,)).fetchone()
            if old:
                if old['chat_id'] != chat_id or old['answer_id'] != answer_id:
                    raise APIError('다른 대화에서 사용한 요청 ID입니다.', 409)
                return self.unpack(old), False
            active = db.execute('SELECT status FROM runs WHERE chat_id=? AND parent_run_id IS NULL ORDER BY created_at DESC LIMIT 1', (chat_id,)).fetchone()
            if active and active['status'] not in TERMINAL:
                raise APIError('이 대화의 작업이 진행 중입니다. 다른 대화를 사용할 수 있습니다.', 409)
            run_id = str(uuid4()); stamp = now()
            db.execute('INSERT INTO runs(id,chat_id,answer_id,request_id,project_id,status,config,history,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?)',
                       (run_id, chat_id, answer_id, request_id, project_id, 'queued', encode(config), encode(history), stamp, stamp))
            from .chronology import record
            record(db,chat_id,config.get('source_message_id'),config.get('prompt'),stamp)
            self._event(db, run_id, 'run.queued', {'run_id': run_id, 'model': config['model']})
        return self.get(run_id), True

    @staticmethod
    def unpack(row):
        value = dict(row)
        value['config'] = json.loads(value['config'])
        value['history'] = json.loads(value['history'])
        for field in ('contract','envelope'):
            if value[field] is not None:
                value[field] = json.loads(value[field])
        return value

    def get(self, run_id):
        with self.connect() as db:
            row = db.execute('SELECT * FROM runs WHERE id=?', (run_id,)).fetchone()
            if not row:
                raise APIError('작업을 찾을 수 없습니다.', 404)
            return self.unpack(row)

    def latest(self, chat_id, completed=False):
        with self.connect() as db:
            sql = 'SELECT * FROM runs WHERE chat_id=? AND parent_run_id IS NULL' + (" AND status='completed'" if completed else '') + ' ORDER BY created_at DESC LIMIT 1'
            row = db.execute(sql, (chat_id,)).fetchone()
            return self.unpack(row) if row else None

    def active(self):
        with self.connect() as db:
            rows = db.execute('SELECT id,status,chat_id,answer_id,created_at,parent_run_id FROM runs ORDER BY created_at DESC').fetchall()
            return [dict(row) for row in rows if row['status'] not in TERMINAL]

    def event(self, run_id, kind, value):
        with self.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            return self._event(db, run_id, kind, value)

    def events(self, run_id, after=0, limit=100):
        with self.connect() as db:
            rows = db.execute('SELECT * FROM events WHERE run_id=? AND seq>? ORDER BY seq LIMIT ?', (run_id, after, limit)).fetchall()
            return [dict(seq=r['seq'], type=r['type'], data=json.loads(r['payload']), created_at=r['created_at']) for r in rows]

    def update(self, run_id, **values):
        if not values or set(values) - {'status', 'content', 'note', 'step', 'cancel_requested', 'config', 'history'}:
            raise ValueError('Invalid run fields')
        values = {k: encode(v) if k in ('history', 'config') else v for k, v in values.items()}
        values['updated_at'] = now()
        with self.connect() as db:
            db.execute('UPDATE runs SET '+','.join(k+'=?' for k in values)+' WHERE id=?', (*values.values(), run_id))

    def transition(self, run_id, status, note='', **values):
        with self.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            db.execute('UPDATE runs SET status=?,note=?,updated_at=? WHERE id=?', (status, note, now(), run_id))
            self._event(db, run_id, 'run.'+status, dict(status=status, note=note, **values))
            if status=='waiting_approval':
                self._event(db,run_id,'progress.report',{'phase':'approval','text':'승인 대기 중','kind':'activity'})
        if self.on_transition and not self.get(run_id)['parent_run_id']:
            self.on_transition(run_id, status)

    def save_response(self, run_id, step, items, history):
        with self.connect() as db:
            for ordinal, item in enumerate(items):
                db.execute('INSERT OR REPLACE INTO response_items VALUES(?,?,?,?)', (run_id, step, ordinal, encode(item)))
            db.execute('UPDATE runs SET history=?,step=?,updated_at=? WHERE id=?', (encode(history), step, now(), run_id))

    def prepare_calls(self, run_id, step, calls):
        with self.connect() as db:
            for call in calls:
                db.execute('INSERT INTO tool_calls VALUES(?,?,?,?,?,?,NULL)', (run_id, step, call['call_id'], call['name'], call['arguments'], 'prepared'))

    def tool_result(self, run_id, step, call_id, status, value=None):
        with self.connect() as db:
            db.execute('UPDATE tool_calls SET status=?,result=? WHERE run_id=? AND step=? AND call_id=?',
                       (status, encode(value) if value is not None else None, run_id, step, call_id))

    def receipt(self, run_id, step, response_id, model, usage, purpose='tool_loop'):
        with self.connect() as db:
            inserted = db.execute('INSERT OR IGNORE INTO receipts VALUES(?,?,?,?,?,?,?)',
                (response_id, run_id, step, purpose, model, encode(usage), now())).rowcount
        return bool(inserted)

    def put_outbox(self, key, kind, payload):
        with self.connect() as db:
            db.execute('INSERT OR REPLACE INTO outbox(id,kind,payload,created_at) VALUES(?,?,?,?)', (key, kind, encode(payload), now()))

    def recover(self, preserve=()):
        interrupted = [run for run in self.active() if run['id'] not in preserve]
        with self.connect() as db:
            db.execute("UPDATE tool_calls SET status='unknown' WHERE status IN ('prepared','started')")
            for run in interrupted:
                db.execute("UPDATE runs SET status='recovery_required',note=?,updated_at=? WHERE id=?",
                           ('서버가 재시작됐습니다. 이전 도구를 자동으로 재실행하지 않습니다.', now(), run['id']))
                self._event(db, run['id'], 'run.recovery_required', {'status':'recovery_required', 'note':'서버 재시작 후 상태 확인이 필요합니다.'})
        return interrupted

    def run_cost_usd(self, run_id):
        """Return total estimated USD spent by this run and any child worker runs."""
        from .pricing import estimate_cost
        with self.connect() as db:
            rows = db.execute(
                """SELECT r.model, r.usage FROM receipts r
                   WHERE r.run_id=? OR r.run_id IN (SELECT id FROM runs WHERE parent_run_id=?)""",
                (run_id, run_id),
            ).fetchall()
        total = 0.0
        for row in rows:
            try:
                usage = json.loads(row['usage'])
            except (TypeError, ValueError):
                continue
            cost = estimate_cost(row['model'], usage)
            if cost is not None:
                total += cost
        return round(total, 6)

    def run_usage_totals(self, run_id):
        """Return authoritative cumulative token & cache totals for a single run."""
        with self.connect() as db:
            receipts = [json.loads(row[0]) for row in db.execute('SELECT usage FROM receipts WHERE run_id=?', (run_id,))]
        totals = {key: sum(row.get(key, 0) for row in receipts) for key in TOKEN_FIELDS}
        observed = [(row.get('input_tokens', 0), *cache_counts(row)) for row in receipts]
        if any(read is not None for _, read, _ in observed):
            totals['cached_input_tokens'] = sum(read or 0 for _, read, _ in observed)
            totals['cache_measured_input_tokens'] = sum(total for total, read, _ in observed if read is not None)
        return totals

    def save_compaction(self, chat_id, summary, *, focus='', before_tokens=0, after_tokens=0,
                        cutoff_message_id=None, retained_count=0, model=''):
        cid = str(uuid4())
        stamp = now()
        with self.connect() as db:
            db.execute(
                '''INSERT INTO chat_compactions
                   (id, chat_id, summary, focus, before_tokens, after_tokens,
                    cutoff_message_id, retained_count, model, created_at)
                   VALUES(?,?,?,?,?,?,?,?,?,?)''',
                (cid, chat_id, summary, focus, int(before_tokens), int(after_tokens),
                 cutoff_message_id, int(retained_count), model, stamp),
            )
        return {
            'id': cid, 'chat_id': chat_id, 'summary': summary, 'focus': focus,
            'before_tokens': int(before_tokens), 'after_tokens': int(after_tokens),
            'cutoff_message_id': cutoff_message_id, 'retained_count': int(retained_count),
            'model': model, 'created_at': stamp,
        }

    def latest_compaction(self, chat_id):
        with self.connect() as db:
            row = db.execute(
                'SELECT * FROM chat_compactions WHERE chat_id=? ORDER BY created_at DESC LIMIT 1',
                (chat_id,),
            ).fetchone()
        return dict(row) if row else None

    def delete_compactions(self, chat_id):
        with self.connect() as db:
            db.execute('DELETE FROM chat_compactions WHERE chat_id=?', (chat_id,))

    def public(self, run_id):
        value = self.get(run_id)
        result = {k:value[k] for k in ('id','chat_id','answer_id','project_id','status','content','note','step','created_at','updated_at','cancel_requested')}
        result['mode'] = value['config'].get('mode', 'act')
        if value['config'].get('worktree'):result['worktree']=value['config']['worktree']
        result['workers_enabled']=bool(value['config'].get('workers',{}).get('enabled'))
        if value['parent_run_id']:
            result['parent_run_id']=value['parent_run_id']
        from config import provider_for
        result.update(model=value['config']['model'],provider=provider_for(value['config']['model']), reasoning_effort=value['config']['reasoning_effort'])
        with self.connect() as db:
            receipt_rows = [(row['model'], json.loads(row['usage'])) for row in db.execute('SELECT model, usage FROM receipts WHERE run_id=?', (run_id,))]
            receipts = [row[1] for row in receipt_rows]
            usage = {key:sum(row.get(key, 0) for row in receipts) for key in TOKEN_FIELDS}
            observed = [(row.get('input_tokens', 0), *cache_counts(row)) for row in receipts]
            if any(read is not None for _, read, _ in observed):
                usage['cached_input_tokens'] = sum(read or 0 for _, read, _ in observed)
                usage['cache_measured_input_tokens'] = sum(total for total, read, _ in observed if read is not None)
            if any(write is not None for _, _, write in observed):
                usage['cache_creation_input_tokens'] = sum(write or 0 for _, _, write in observed)
            from .pricing import estimate_cost
            costs = [c for m, u in receipt_rows if (c := estimate_cost(m, u)) is not None]
            if costs:
                usage['estimated_usd'] = round(sum(costs), 6)
            result['usage'] = usage
            if value['config'].get('max_cost_usd') is not None:
                result['max_cost_usd'] = value['config']['max_cost_usd']
            result['unknown_usage_requests'] = sum(not all(key in row for key in TOKEN_FIELDS) for row in receipts)
            result['unknown_usage_requests'] += db.execute("SELECT COUNT(*) FROM events WHERE run_id=? AND type='usage.unknown'",(run_id,)).fetchone()[0]
            result['projection_pending'] = bool(db.execute('SELECT 1 FROM outbox WHERE id=?',('publish:'+run_id,)).fetchone())
            result['approvals'] = [dict(r) for r in db.execute("""SELECT a.id,a.tool,a.args,a.status,r.task_key AS worker
                FROM approvals a JOIN runs r ON r.id=a.run_id
                WHERE (r.id=? OR r.parent_run_id=?) AND a.status='pending'""",(run_id,run_id))]
            from .progress import public_reports
            result['progress'] = public_reports(db,run_id)
            plan = db.execute("SELECT payload FROM events WHERE run_id=? AND type='plan.updated' ORDER BY seq DESC LIMIT 1",(run_id,)).fetchone()
            if plan:result['plan']=json.loads(plan['payload'])['steps']
            decision = db.execute("SELECT payload FROM events WHERE run_id=? AND type='run.decisions' ORDER BY seq DESC LIMIT 1", (run_id,)).fetchone()
            if decision:
                result['decisions'] = json.loads(decision['payload'])
            rules = db.execute("SELECT payload FROM events WHERE run_id=? AND type='repository_rules.loaded' ORDER BY seq LIMIT 100",(run_id,))
            result['repository_rules']=[item for row in rules for item in json.loads(row['payload'])['paths']]
            pstate = db.execute('SELECT state FROM persistent_states WHERE run_id=?', (run_id,)).fetchone()
            if pstate:
                from .persistent import public_state
                result['persistent'] = public_state(json.loads(pstate['state']))
            ctx = db.execute(
                "SELECT payload FROM events WHERE run_id=? AND type='context.usage' ORDER BY seq DESC LIMIT 1",
                (run_id,),
            ).fetchone()
            if ctx:
                result['context'] = json.loads(ctx['payload'])
            pending_qs = db.execute(
                """SELECT id, title, questions, status, created_at
                   FROM user_questions WHERE run_id=? AND status='pending' ORDER BY created_at ASC""",
                (run_id,),
            ).fetchall()
            if pending_qs:
                result['pending_questions'] = [
                    {
                        'id': row['id'], 'title': row['title'],
                        'questions': json.loads(row['questions']),
                        'status': row['status'], 'created_at': row['created_at'],
                    }
                    for row in pending_qs
                ]
        return result
