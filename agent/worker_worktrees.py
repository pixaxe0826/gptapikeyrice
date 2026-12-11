"""Private Git worktrees and serialized integration for write-tier workers."""
from contextlib import ExitStack
import os
from pathlib import Path, PurePosixPath
import sqlite3
import subprocess
from threading import RLock

from provider import APIError
from . import task_worktree
from .files import MAX_FILE, stage_file, version
from .policy import PermissionDenied
from .processes import environment
from .store import TERMINAL
from .transport import Cancelled


WRITE_TOOLS = frozenset({'write_file', 'apply_patch', 'git_commit'})
MAX_CHANGED = 20
MAX_TOTAL_BYTES = 16_000_000


def within(path, scope):
    parts = PurePosixPath(path).parts
    prefix = PurePosixPath(scope).parts
    return parts[:len(prefix)] == prefix


class WorkerWorktrees:
    def __init__(self, workers):
        self.workers = workers
        self.manager = workers.manager
        self.store = workers.store
        self.lock = RLock()
        with self.store.connect() as db:
            db.execute('''CREATE TABLE IF NOT EXISTS worker_worktrees(
                run_id TEXT PRIMARY KEY, source_id TEXT NOT NULL, branch TEXT NOT NULL,
                base TEXT, state TEXT NOT NULL, integrated_commit TEXT, reported_commit TEXT)''')

    @property
    def router(self):
        return self.manager.router

    def validate_parent(self, parent):
        config = self.router.projects.get(parent['project_id'])['config']
        if parent['config'].get('mode') != 'act' or not parent['config']['workers'].get('write_enabled'):
            raise PermissionDenied('쓰기 하위 작업을 사용하려면 실행 모드와 작업 설정에서 쓰기를 허용하세요.')
        if config['backend'] != 'local' or not config['commands'] or config.get('git_directory', '.') != '.':
            raise PermissionDenied('쓰기 하위 작업에는 명령 실행이 허용된 로컬 Git 프로젝트의 저장소 루트가 필요합니다.')

    def canonical(self, project_id, path):
        relative = PurePosixPath(path)
        if (not relative.parts or relative.is_absolute() or '..' in relative.parts or
                relative.as_posix() != path or '\\' in path or any(ord(char)<32 for char in path)):
            raise PermissionDenied('쓰기 범위에는 정규화된 프로젝트 상대 경로를 지정하세요.')
        root = Path(self.router.projects.get(project_id)['root']).resolve()
        target = self.router.files.path(project_id,path,directory=True)
        if root / path != target:
            raise PermissionDenied('쓰기 하위 작업은 심볼릭 링크 경로를 변경할 수 없습니다.')
        return path

    def scope(self, parent, paths):
        self.validate_parent(parent)
        if not 1 <= len(paths) <= MAX_CHANGED:
            raise APIError('쓰기 범위를 1~20개 지정하세요.')
        for path in paths:
            self.canonical(parent['project_id'],path)

    def check_paths(self, child, paths):
        if not 1 <= len(paths) <= MAX_CHANGED:
            raise APIError('변경할 파일을 1~20개 지정하세요.')
        resolved = [self.canonical(child['project_id'],path) for path in paths]
        if any(not any(within(path,scope) for scope in child['contract']['write_scope']) for path in resolved):
            raise PermissionDenied('하위 작업의 쓰기 범위를 벗어났습니다.')
        return resolved

    def metadata(self, child_id):
        with self.store.connect() as db:
            return db.execute('SELECT * FROM worker_worktrees WHERE run_id=?',(child_id,)).fetchone()

    def git(self, project_id, *args, allow_failure=False):
        root = Path(self.router.projects.get(project_id)['root'])
        env = {key:value for key,value in environment().items() if not key.startswith('GIT_')}
        env.update(GIT_LITERAL_PATHSPECS='1',GIT_TERMINAL_PROMPT='0')
        result = subprocess.run(['git','-C',str(root),'-c','core.hooksPath='+os.devnull,
                                 '-c','core.fsmonitor=false','-c','commit.gpgSign=false',*args],
                                env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=15)
        if result.returncode and not allow_failure:
            raise APIError('쓰기 하위 작업의 Git 작업이 실패했습니다: '+args[0],409)
        return result

    def prepare(self, child):
        with self.lock:
            if self.manager.cancelled(child['id']):
                raise Cancelled()
            metadata = self.metadata(child['id'])
            if metadata is not None:
                if metadata['state'] != 'ready':
                    raise APIError('이 하위 작업의 worktree가 닫혔습니다.',409)
                return
            parent = self.store.get(child['parent_run_id'])
            self.validate_parent(parent)
            source = self.router.projects.get(parent['project_id'])
            if self.git(source['id'],'rev-parse','--show-prefix').stdout.strip():
                raise APIError('프로젝트 위치를 Git 저장소 루트로 지정하세요.',409)
            branch = 'gpt-local/worker-'+child['id']
            with self.store.connect() as db:
                db.execute('INSERT INTO worker_worktrees VALUES(?,?,?,?,?,NULL,NULL)',
                           (child['id'],source['id'],branch,None,'creating'))
            try:
                project, worktree = task_worktree.create(self.router,source,branch,private_id=child['id'])
                with self.store.connect() as db:
                    db.execute("UPDATE worker_worktrees SET base=?,state='ready' WHERE run_id=?",
                               (worktree['base_commit'],child['id']))
                    db.execute('UPDATE runs SET project_id=? WHERE id=?',(project['id'],child['id']))
                child['project_id'] = project['id']
            except (APIError,OSError,sqlite3.Error):
                self.discard(child)
                raise

    def operate(self, child, name, args, operation):
        with self.lock:
            if self.manager.cancelled(child['id']) or self.store.get(child['id'])['status'] in TERMINAL:
                raise Cancelled()
            parent = self.store.get(child['parent_run_id'])
            self.validate_parent(parent)
            metadata = self.metadata(child['id'])
            if metadata is None or metadata['state'] != 'ready':
                raise PermissionDenied('쓰기 작업의 전용 worktree가 필요합니다.')
            paths = self.check_paths(child,args['paths'] if name=='git_commit' else [args['path']])
            if name != 'git_commit':
                return operation()
            message = args['message']
            if not message.strip() or len(message)>4000:
                raise APIError('커밋 메시지를 확인하세요.')
            repo = child['project_id']
            ref = self.git(repo,'symbolic-ref','HEAD').stdout.decode().strip()
            if ref != 'refs/heads/'+metadata['branch']:
                raise APIError('쓰기 하위 작업 전용 브랜치를 확인하세요.',409)
            if any(not self.router.files.path(repo,path).is_file() for path in paths):
                raise APIError('개별 일반 파일만 커밋할 수 있습니다.',409)
            self.git(repo,'add','--',*paths)
            self.git(repo,'-c','user.name=GPT Local worker','-c','user.email=worker@gpt-local.invalid',
                     'commit','--only','-m',message,'--',*paths)
            commit = self.git(repo,'rev-parse','HEAD').stdout.decode().strip()
            return {'status':'completed','commit':commit,'paths':paths}

    def changed(self, child, metadata):
        source = metadata['source_id']
        commit = self.git(source,'rev-parse','--verify','refs/heads/'+metadata['branch']).stdout.decode().strip()
        base = metadata['base']
        if commit == base:
            return commit,[]
        self.git(source,'merge-base','--is-ancestor',base,commit)
        delta = self.git(source,'diff','--raw','-z','--no-renames','--no-abbrev',base,commit).stdout
        if not delta:
            return commit,[]
        fields = delta.removesuffix(b'\0').split(b'\0')
        pairs = list(zip(fields[::2],fields[1::2]))
        if len(fields) != len(pairs)*2 or len(pairs) > MAX_CHANGED:
            raise APIError('최대 20개 파일의 변경만 통합할 수 있습니다.',409)
        changes = []
        total = 0
        for description,raw_path in pairs:
            old_mode,new_mode,before_id,after_id,action = description.decode('ascii').split()
            path = raw_path.decode('utf-8')
            self.check_paths(child,[path])
            self.canonical(source,path)
            if action not in ('A','M') or new_mode not in ('100644','100755') or (action=='M' and old_mode[1:]!=new_mode):
                raise APIError('쓰기 하위 작업은 일반 파일의 내용 추가와 수정만 통합할 수 있습니다.',409)
            blob_ids = [after_id] + ([before_id] if action=='M' else [])
            sizes = [int(self.git(source,'cat-file','-s',blob).stdout) for blob in blob_ids]
            total += sum(sizes)
            if max(sizes)>MAX_FILE or total>MAX_TOTAL_BYTES:
                raise APIError('통합할 파일의 크기 한도를 초과했습니다.',413)
            blobs = [self.git(source,'cat-file','blob',blob).stdout for blob in blob_ids]
            changes.append((path,blobs[1] if action=='M' else None,blobs[0],int(new_mode,8)))
        return commit,changes

    def record_result(self, child, arguments):
        with self.lock:
            metadata = self.metadata(child['id'])
            commit, changes = self.changed(child, metadata)
            if self.git(child['project_id'],'status','--porcelain','-z','--untracked-files=all').stdout:
                raise APIError('보고 전에 쓰기 범위의 모든 변경을 커밋하세요.')
            if sorted(arguments['files_changed']) != sorted(change[0] for change in changes):
                raise APIError('files_changed에는 전용 브랜치에 커밋된 경로를 정확히 넣으세요.')
            if arguments['status']=='completed' and not changes:
                raise APIError('완료 결과에는 적어도 하나의 커밋된 파일이 필요합니다.')
            with self.store.connect() as db:
                db.execute('UPDATE worker_worktrees SET reported_commit=? WHERE run_id=?',(commit,child['id']))

    def integrate(self, parent, child):
        with self.lock, ExitStack() as stage:
            self.validate_parent(parent)
            metadata = self.metadata(child['id'])
            if metadata is None or metadata['source_id']!=parent['project_id']:
                raise APIError('이 작업에 통합할 전용 브랜치가 없습니다.',409)
            if metadata['state'] in ('integrated','cleaned'):
                return {'status':'completed','commit':metadata['integrated_commit'],'already_integrated':True}
            if metadata['state']!='ready' or child['status']!='completed' or child['envelope']['status'] not in ('completed','partial'):
                raise APIError('완료된 쓰기 하위 작업의 커밋을 선택하세요.',409)
            commit, changes = self.changed(child,metadata)
            if commit != metadata['reported_commit']:
                raise APIError('하위 작업의 보고 이후 전용 브랜치가 변경됐습니다.',409)
            if not changes:
                raise APIError('전용 브랜치에 커밋된 변경이 없습니다.',409)
            project_id = parent['project_id']
            files = self.router.files
            pending,conflicts = [],[]
            for path,before,after,mode in sorted(changes):
                target = files.path(project_id,path)
                stage.enter_context(files.file_lock(target))
                try:
                    observed_version = version(target)
                    actual = target.read_bytes() if observed_version and observed_version[2]<=MAX_FILE else None
                    if actual != before or (observed_version is not None and actual is None):
                        conflicts.append(path)
                        continue
                except (APIError,OSError):
                    conflicts.append(path)
                    continue
                pending.append((target,path,before,after,mode,observed_version))
            if conflicts:
                return {'status':'blocked','error':'Parent files changed since the worker branched. Resolve these paths before retrying.',
                        'conflicts':conflicts}
            staged, applied = [], []
            try:
                for target,path,before,after,mode,observed_version in pending:
                    target.parent.mkdir(parents=True,exist_ok=True)
                    revised = stage_file(target,after,observed_version[-1] if observed_version else mode)
                    stage.callback(revised.unlink,missing_ok=True)
                    rollback = stage_file(target,before,observed_version[-1]) if before is not None else None
                    if rollback:
                        stage.callback(rollback.unlink,missing_ok=True)
                    staged.append((target,path,before,after,observed_version,revised,rollback))
                with self.store.connect() as db:
                    db.execute('BEGIN IMMEDIATE')
                    for target,path,before,after,observed_version,revised,rollback in staged:
                        if self.manager.cancelled(parent['id']):
                            raise Cancelled()
                        if (target!=files.path(project_id,path) or version(target)!=observed_version or
                                (observed_version and target.read_bytes()!=before)):
                            raise APIError('통합 중 파일이 변경됐습니다: '+path,409)
                        os.replace(revised,target)
                        after_version = version(target)
                        applied.append((target,after_version,rollback))
                        files.record_change(db,project_id,path,parent['id'],before,after,observed_version,after_version)
                    db.execute("UPDATE worker_worktrees SET state='integrated',integrated_commit=? WHERE run_id=?",
                               (commit,child['id']))
            except (APIError,Cancelled,OSError,sqlite3.Error):
                for target,expected,rollback in reversed(applied):
                    if version(target)==expected:
                        if rollback:
                            os.replace(rollback,target)
                        else:
                            target.unlink()
                raise
            self.discard(child)
            return {'status':'completed','commit':commit,'paths':[item[0] for item in changes]}

    def discard(self, child):
        with self.lock:
            metadata = self.metadata(child['id'])
            if not metadata or metadata['state'] in ('discarded','cleaned'):
                return
            try:
                project = self.router.projects.get(child['id'])
            except APIError as exc:
                if exc.status!=404:
                    raise
                project = None
            source, branch = metadata['source_id'], metadata['branch']
            try:
                if project and Path(project['root']).exists():
                    self.git(source,'worktree','remove','--force',project['root'])
                ref = self.git(source,'show-ref','--verify','--quiet','refs/heads/'+branch,allow_failure=True)
                if ref.returncode==0:
                    self.git(source,'branch','-D','--',branch)
                state = 'cleaned' if metadata['state']=='integrated' else 'discarded'
                with self.store.connect() as db:
                    db.execute('UPDATE worker_worktrees SET state=? WHERE run_id=?',(state,child['id']))
            except (APIError,OSError,subprocess.SubprocessError):
                self.store.event(child['parent_run_id'],'task.cleanup_failed',{'task_key':child['task_key']})

    def recover(self):
        with self.store.connect() as db:
            ids = [row[0] for row in db.execute("""SELECT w.run_id FROM worker_worktrees w
                JOIN runs r ON r.id=w.run_id JOIN runs p ON p.id=r.parent_run_id
                WHERE w.state='creating' OR w.state='integrated'
                    OR (w.state='ready' AND (r.status!='completed' OR p.status NOT IN ('waiting_children','queued','running','waiting_approval')))""")]
        for identifier in ids:
            self.discard(self.store.get(identifier))
