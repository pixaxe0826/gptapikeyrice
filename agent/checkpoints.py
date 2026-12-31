"""Restore file-tool changes only when their exact versions are still current."""
from contextlib import ExitStack
import difflib
import hashlib
import json
import os
from pathlib import Path
import sqlite3

from provider import APIError
from .files import MAX_FILE, digest, redact, stage_file, version
from .store import TERMINAL, now


class Checkpoints:
    def __init__(self, router):
        self.router = router
        self.files = router.files
        self.store = router.store
        with self.store.connect() as db:
            db.execute('''CREATE TABLE IF NOT EXISTS checkpoint_restores(
                run_id TEXT PRIMARY KEY, restored_at TEXT NOT NULL)''')

    def listing(self, chat_id):
        from uuid import UUID
        from knowledge import VaultError
        try:
            chat_id = str(UUID(str(chat_id)))
        except (ValueError, TypeError, AttributeError):
            raise APIError('대화 ID를 확인하세요.') from None
        try:
            self.router.manager.server.vault.get(chat_id)
        except (APIError, VaultError) as exc:
            if getattr(exc, 'status', 500) == 404:
                return []
            raise
        with self.store.connect() as db:
            rows = db.execute('''SELECT r.id AS run_id, r.answer_id, r.created_at, r.status,
                COUNT(DISTINCT f.path) AS file_count, u.restored_at
                FROM runs r JOIN file_changes f ON f.run_id=r.id
                JOIN checkpoint_changes c ON c.change_id=f.id
                LEFT JOIN checkpoint_restores u ON u.run_id=r.id WHERE r.chat_id=? AND r.parent_run_id IS NULL
                GROUP BY r.id ORDER BY r.created_at DESC LIMIT 100''', (chat_id,)).fetchall()
        return [dict(row) for row in rows if row['status'] in TERMINAL]

    def changes(self, run):
        with self.store.connect() as db:
            rows = db.execute('''SELECT f.*,c.before_version,c.after_version,c.before_bytes
                FROM file_changes f JOIN checkpoint_changes c ON c.change_id=f.id
                WHERE f.run_id=? AND f.project_id=? ORDER BY f.rowid''',
                              (run['id'], run['project_id'])).fetchall()
            restored = db.execute('SELECT 1 FROM checkpoint_restores WHERE run_id=?', (run['id'],)).fetchone()
        if run['parent_run_id'] or run['status'] not in TERMINAL or restored:
            raise APIError('완료된 미복원 작업만 되돌릴 수 있습니다.', 409)
        if not rows:
            raise APIError('이 작업에 기록된 파일 변경이 없습니다.', 404)
        return rows

    def inspect(self, run, rows):
        first_last = {}
        conflicts = set()
        for row in rows:
            path = row['path']
            first, last = first_last.get(path, (row, None))
            if last and (row['before_hash'], row['before_version']) != (last['after_hash'], last['after_version']):
                conflicts.add(path)
            first_last[path] = first, row

        records, plan = [], []
        root = Path(self.router.projects.get(run['project_id'])['root']).resolve()
        for path, (first, last) in sorted(first_last.items()):
            try:
                target = self.files.path(run['project_id'], path)
                if target != root / path or version(target) != json.loads(last['after_version']) or target.stat().st_size > MAX_FILE:
                    conflicts.add(path)
                elif digest(target.read_bytes()) != last['after_hash']:
                    conflicts.add(path)
            except (APIError, OSError):
                conflicts.add(path)
            restore_diff = ''.join(difflib.unified_diff(
                last['after_text'].splitlines(True), first['before_text'].splitlines(True),
                fromfile='a/' + path, tofile='/dev/null' if first['before_hash'] is None else 'b/' + path,
            ))
            records.append({'path': path, 'diff': redact(restore_diff[:24000]),
                            'truncated': len(restore_diff) > 24000, 'conflict': path in conflicts})
            if path not in conflicts:
                plan.append((target, first, last))
        token = hashlib.sha256(json.dumps([row['id'] for row in rows]).encode()).hexdigest()
        return {'files': records, 'preview_token': token, 'can_restore': not conflicts}, plan

    def preview(self, run_id):
        run = self.store.get(run_id)
        return self.inspect(run, self.changes(run))[0]

    def restore(self, run_id, token):
        with self.router.manager.server.state_lock, ExitStack() as stack:
            run = self.store.get(run_id)
            root = Path(self.router.projects.get(run['project_id'])['root']).resolve()
            for candidate in self.store.active():
                if not candidate['project_id']:
                    continue
                project = self.router.projects.get(candidate['project_id'])
                candidate_root = Path(project['root']).resolve()
                if candidate_root.is_relative_to(root) or root.is_relative_to(candidate_root):
                    raise APIError('관련 작업 폴더에서 실행 중인 작업이 있습니다.', 409)
            rows = self.changes(run)
            targets = sorted({self.files.path(run['project_id'], row['path']) for row in rows})
            for target in targets:
                stack.enter_context(self.files.file_lock(target))
            details, plan = self.inspect(run, rows)
            if not details['can_restore'] or token != details['preview_token']:
                raise APIError('파일이 바뀌었거나 미리보기가 오래됐습니다. diff를 다시 확인하세요.', 409)
            staged = []
            applied = []
            try:
                for target, first, last in plan:
                    expected = json.loads(last['after_version'])
                    current = target.read_bytes()
                    if version(target) != expected or digest(current) != last['after_hash']:
                        raise APIError('복원 전에 파일이 변경됐습니다.', 409)
                    rollback = stage_file(target, current, expected[-1])
                    stack.callback(rollback.unlink, missing_ok=True)
                    before = json.loads(first['before_version'])
                    original = stage_file(target, first['before_bytes'], before[-1]) if before else None
                    if original:
                        stack.callback(original.unlink, missing_ok=True)
                    staged.append((target, expected, original, rollback))
                for target, expected, original, rollback in staged:
                    if version(target) != expected:
                        raise APIError('복원 전에 파일이 변경됐습니다.', 409)
                    if original:
                        os.replace(original, target)
                    else:
                        target.unlink()
                    applied.append((target, version(target), rollback))
                with self.store.connect() as db:
                    db.execute('INSERT INTO checkpoint_restores VALUES(?,?)', (run_id, now()))
            except (APIError, OSError, sqlite3.Error):
                for target, expected, rollback in reversed(applied):
                    if version(target) == expected:
                        os.replace(rollback, target)
                raise
            return {'restored': [row['path'] for row in details['files']]}
