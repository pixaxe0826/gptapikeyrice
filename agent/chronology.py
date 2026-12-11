"""Source chronology is derived from actual submissions, never chat save/extraction dates."""
from datetime import datetime,timezone
import hashlib
import re

DDL='''CREATE TABLE IF NOT EXISTS message_clock(chat_id TEXT,message_id TEXT,source_hash TEXT,submitted_at TEXT,decisive INTEGER,
    PRIMARY KEY(chat_id,message_id,source_hash));
    CREATE TABLE IF NOT EXISTS message_clock_progress(id INTEGER PRIMARY KEY,last_row INTEGER);
    INSERT OR IGNORE INTO message_clock_progress VALUES(1,0);'''

DECISION=re.compile(r'확정|결정|정했|변경해|변경하|변경했|바꿔|바꾸자|취소해|취소했|앞으로|이제는|대신|쓰자|써줘|써라|사용해|사용하자|진행해|적용해|유지해|\b(?:decided|confirmed|from now on|use|switch to|replace|cancel)\b',re.I)
TENTATIVE=re.compile(r'[?？]|할까|어때|어떨|만약|가정|미정|검토중|검토 중|고려 중|제안|후보|(?:확정|결정)\s*(?:하지\s*않|되지\s*않|안\s*했)|(?:변경|바꾸|사용|확정|결정).{0,5}(?:하면|한다면)|\b(?:if|maybe|might|could|consider|proposal|suggest)\b',re.I)


def decisive(text):
    return bool(DECISION.search(text) and not TENTATIVE.search(text))


def record(db,chat_id,message_id,prompt,stamp):
    if not isinstance(message_id,str) or not isinstance(prompt,str) or not prompt.strip():return
    try:
        parsed=datetime.fromisoformat(stamp.replace('Z','+00:00'))
        if parsed.tzinfo is None:return
        stamp=parsed.astimezone(timezone.utc).isoformat()
    except (ValueError,TypeError,AttributeError):return
    candidate=any(decisive(part) for part in re.split(r'(?<=[.!?。！？])\s+|\n+',prompt))
    db.execute('''INSERT INTO message_clock VALUES(?,?,?,?,?) ON CONFLICT(chat_id,message_id,source_hash)
        DO UPDATE SET submitted_at=min(submitted_at,excluded.submitted_at)''',
        (chat_id,message_id,hashlib.sha256(prompt.encode()).hexdigest(),stamp,int(candidate)))


class Chronology:
    def __init__(self,store):self.store=store
    def sync(self):
        # One-time incremental backfill: read only the two needed JSON fields, not full histories.
        while True:
            with self.store.connect() as db:
                db.execute('BEGIN IMMEDIATE')
                last=db.execute('SELECT last_row FROM message_clock_progress WHERE id=1').fetchone()[0];count=0
                rows=db.execute("SELECT rowid,chat_id,json_extract(config,'$.source_message_id') AS mid,json_extract(config,'$.prompt') AS prompt,created_at FROM runs WHERE rowid>? ORDER BY rowid LIMIT 256",(last,))
                for row in rows:
                    record(db,row['chat_id'],row['mid'],row['prompt'],row['created_at']);last=row['rowid'];count+=1
                if count:db.execute('UPDATE message_clock_progress SET last_row=max(last_row,?) WHERE id=1',(last,))
            if count<256:break
    def project_has_decisions(self, project_id):
        with self.store.connect() as db:
            return db.execute("""SELECT 1 FROM chat_projects c
                JOIN message_clock m ON m.chat_id = c.chat_id
                WHERE c.project_id=? AND m.decisive=1 LIMIT 1""", (project_id,)).fetchone() is not None

    def times(self,chat_ids):
        self.sync();result={}
        with self.store.connect() as db:
            for chat_id in chat_ids:
                for row in db.execute('SELECT * FROM message_clock WHERE chat_id=?',(chat_id,)):
                    result[(chat_id,row['message_id'],row['source_hash'])]=dict(row)
        return result
    @staticmethod
    def annotate(source,times):
        row=times.get((source['chat_id'],source['message_id'],source['source_hash'])) if source['role']=='user' else None
        return dict(source,submitted_at=row['submitted_at'] if row else None,time_basis='run_submission' if row else 'unknown',decision_candidate=bool(row and row['decisive']))
    @staticmethod
    def after(previous,latest):
        if previous['chat_id']==latest['chat_id']:
            return latest['message_index']>previous['message_index']
        return bool(previous.get('submitted_at') and latest.get('submitted_at') and latest['submitted_at']>previous['submitted_at'])
