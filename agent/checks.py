"""Validate a project's completion check against the current workspace."""
import hashlib
import os
import stat

from provider import APIError
from .search import paths
from .store import encode


def validate_command(value):
    if (not isinstance(value, list) or len(value) > 100
            or any(not isinstance(arg, str) or len(arg) > 4000 or '\0' in arg for arg in value)
            or (value and not value[0].strip())):
        raise APIError('check_command에는 실행 파일과 인자를 배열로 입력하세요.')
    from .files import redact
    if redact(encode(value)) != encode(value):
        raise APIError('검사 명령에 비밀값을 저장할 수 없습니다.')
    return value


def fingerprint(files, project_id):
    digest = hashlib.sha256()
    for path in paths(files, project_id, '.', '**'):
        try:
            info = files.path(project_id, path).stat()
        except (APIError, OSError):
            continue
        if stat.S_ISREG(info.st_mode):
            state = (path, info.st_size, info.st_mode, info.st_mtime_ns, info.st_ctime_ns, info.st_ino)
            digest.update(encode(state).encode())
    return digest.hexdigest()


class CompletionCheck:
    def __init__(self, router):
        self.router = router
        self.store = router.store
        with self.store.connect() as db:
            db.execute('''CREATE TABLE IF NOT EXISTS completion_checks(
                run_id TEXT PRIMARY KEY, argv TEXT, command_id TEXT, fingerprint TEXT)''')

    def command(self, run):
        return self.router.projects.get(run['project_id'])['config'].get('check_command', [])

    def execute(self, run, cancelled):
        project_id = run['project_id']
        argv = self.command(run)
        if not argv:
            raise APIError('프로젝트 완료 검사 명령을 설정하세요.')
        # Starting a new attempt invalidates any previous passing receipt.
        with self.store.connect() as db:
            db.execute('DELETE FROM completion_checks WHERE run_id=?', (run['id'],))
        before = fingerprint(self.router.files, project_id)
        command = self.router.backends.for_project(project_id).exec(project_id, run['id'], argv=argv, cwd='.',
                                           timeout_seconds=300, background=False)
        while not command['finished'] and not cancelled():
            command = self.router.processes.poll(command['id'], 2)
        after = fingerprint(self.router.files, project_id)
        if not cancelled():
            with self.store.connect() as db:
                db.execute('INSERT OR REPLACE INTO completion_checks VALUES(?,?,?,?)',
                           (run['id'], encode(argv), command['id'], after if before == after else None))
        return self.report(command, before == after)

    @staticmethod
    def report(command, unchanged):
        return {'command_id': command['id'], 'exit_code': command['exit_code'],
                'status': command['status'], 'workspace_unchanged': unchanged,
                'stdout': command['stdout'][-2200:], 'stderr': command['stderr'][-2200:]}

    def blocked(self, run):
        argv = self.command(run)
        if not argv:
            return None
        with self.store.connect() as db:
            previous = db.execute('SELECT * FROM completion_checks WHERE run_id=?', (run['id'],)).fetchone()
        report = {'status': 'blocked', 'error': 'Run run_project_check successfully after the last workspace change.'}
        if previous is None or previous['argv'] != encode(argv):
            return report
        command = self.router.processes.result(previous['command_id'])
        unchanged = previous['fingerprint'] is not None and previous['fingerprint'] == fingerprint(
            self.router.files, run['project_id'])
        if unchanged and command['status'] == 'completed' and command['exit_code'] == 0:
            return None
        report['check'] = self.report(command, unchanged)
        return report
