"""Observed before-and-after workspace state for checks and headless summaries."""
import hashlib
import json
import stat

from provider import APIError
from .files import redact
from .search import paths
from .store import encode


def workspace_state(files, project_id):
    state={}
    for path in paths(files,project_id,'.','**'):
        try:
            info=files.path(project_id,path).stat()
        except (APIError,OSError):
            continue
        if stat.S_ISREG(info.st_mode):
            state[path]=[info.st_size,info.st_mode,info.st_mtime_ns,info.st_ctime_ns,info.st_ino]
    return state


def fingerprint(files,project_id):
    digest=hashlib.sha256()
    for path,version in workspace_state(files,project_id).items():
        digest.update(encode([path,version]).encode())
    return digest.hexdigest()


class WorkspaceReceipts:
    def __init__(self,router):
        self.router=router
        self.store=router.store
        with self.store.connect() as db:
            db.execute('''CREATE TABLE IF NOT EXISTS headless_workspace_receipts(
                run_id TEXT PRIMARY KEY,before_state TEXT NOT NULL,changes TEXT,worktree TEXT)''')

    def start(self,run):
        before=workspace_state(self.router.files,run['project_id'])
        with self.store.connect() as db:
            db.execute('INSERT OR IGNORE INTO headless_workspace_receipts VALUES(?,?,NULL,NULL)',
                       (run['id'],encode(before)))

    def finish(self,run):
        from . import task_worktree
        run_id,project_id=run['id'],run['project_id']
        with self.store.connect() as db:
            receipt=db.execute('SELECT before_state,changes FROM headless_workspace_receipts WHERE run_id=?',
                               (run_id,)).fetchone()
        if receipt is None or receipt['changes'] is not None:return
        before=json.loads(receipt['before_state'])
        after=workspace_state(self.router.files,project_id)
        observed=[{'path':redact(path),'status':'created' if path not in before else
                   'deleted' if path not in after else 'modified','source':'workspace'}
                  for path in sorted(before.keys() | after.keys()) if before.get(path)!=after.get(path)]
        worktree=task_worktree.result(self.router,run)
        with self.store.connect() as db:
            db.execute('UPDATE headless_workspace_receipts SET changes=?,worktree=? WHERE run_id=? AND changes IS NULL',
                       (encode(observed),encode(worktree),run_id))

    def result(self,run):
        run_id,project_id=run['id'],run['project_id']
        changes=self.router.files.changes(project_id,run_id)
        metadata=run['config'].get('worktree')
        with self.store.connect() as db:
            receipt=db.execute('SELECT changes,worktree FROM headless_workspace_receipts WHERE run_id=?',
                               (run_id,)).fetchone()
        if receipt and receipt['changes'] is not None:
            known={change['path'] for change in changes}
            changes += [change for change in json.loads(receipt['changes']) if change['path'] not in known]
            metadata=json.loads(receipt['worktree']) or metadata
        return changes,metadata
