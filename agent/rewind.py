"""Unified conversation + file checkpoint /rewind (time-machine restore)."""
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

VALID_MODES = frozenset({'both', 'code_only', 'chat_only'})


class RewindService:
    """Preview and execute joint or selective conversation & file rollback to any turn."""

    def __init__(self, router):
        self.router = router
        self.files = router.files
        self.store = router.store

    def timeline(self, chat_id):
        """Return rewindable turns in a chat annotated with file checkpoint counts."""
        chat = self.router.manager.server.vault.get(chat_id)
        with self.store.connect() as db:
            run_rows = db.execute('''
                SELECT r.id AS run_id, r.answer_id, r.created_at, r.status,
                       COUNT(DISTINCT f.path) AS file_count, u.restored_at
                FROM runs r
                JOIN file_changes f ON f.run_id=r.id
                JOIN checkpoint_changes c ON c.change_id=f.id
                LEFT JOIN checkpoint_restores u ON u.run_id=r.id
                WHERE r.chat_id=? AND r.parent_run_id IS NULL
                GROUP BY r.id
            ''', (chat_id,)).fetchall()
        by_answer = {r['answer_id']: dict(r) for r in run_rows if r['status'] in TERMINAL}
        turns = []
        for idx, msg in enumerate(chat['messages']):
            cp = by_answer.get(msg['id']) if msg['role'] == 'assistant' else None
            turns.append({
                'index': idx,
                'message_id': msg['id'],
                'role': msg['role'],
                'status': msg.get('status', 'complete'),
                'excerpt': (msg.get('content') or '').strip().replace('\n', ' ')[:140],
                'file_count': cp['file_count'] if cp and not cp['restored_at'] else 0,
                'restored': bool(cp and cp['restored_at']),
                'run_id': cp['run_id'] if cp else None,
            })
        return {
            'chat_id': chat_id,
            'revision': chat['revision'],
            'turns': turns,
        }

    def _plan_for_target(self, chat, message_id):
        idx = next((i for i, m in enumerate(chat['messages']) if m['id'] == message_id), None)
        if idx is None:
            raise APIError('되돌릴 대상 메시지를 찾을 수 없습니다.', 404)
        removed_messages = chat['messages'][idx + 1:]
        removed_answer_ids = [m['id'] for m in removed_messages if m['role'] == 'assistant']
        # Also if user clicked "code_only" on an assistant message itself (meaning revert that turn's files),
        # keep target inclusive for chat; when target is the last message, allow reverting that turn's own files!
        target_msg = chat['messages'][idx]
        if not removed_messages and target_msg['role'] == 'assistant':
            candidate_answer_ids = [target_msg['id']]
        else:
            candidate_answer_ids = removed_answer_ids

        runs_to_revert = []
        rows_all = []
        if candidate_answer_ids:
            placeholders = ','.join('?' for _ in candidate_answer_ids)
            with self.store.connect() as db:
                runs = db.execute(
                    f'''SELECT r.* FROM runs r
                        LEFT JOIN checkpoint_restores u ON u.run_id=r.id
                        WHERE r.chat_id=? AND r.parent_run_id IS NULL
                          AND r.answer_id IN ({placeholders})
                          AND u.run_id IS NULL
                        ORDER BY r.created_at ASC''',
                    (chat['id'], *candidate_answer_ids),
                ).fetchall()
                for r in runs:
                    if r['status'] not in TERMINAL:
                        continue
                    c_rows = db.execute(
                        '''SELECT f.*, c.before_version, c.after_version, c.before_bytes
                           FROM file_changes f
                           JOIN checkpoint_changes c ON c.change_id=f.id
                           WHERE f.run_id=? AND f.project_id=?
                           ORDER BY f.rowid ASC''',
                        (r['id'], r['project_id']),
                    ).fetchall()
                    if c_rows:
                        runs_to_revert.append(dict(r))
                        rows_all.extend(c_rows)

        # Aggregate earliest before-state and latest after-state per (project_id, path) across the chain!
        by_key = {}
        conflicts = set()
        for row in rows_all:
            key = (row['project_id'], row['path'])
            first, last = by_key.get(key, (row, None))
            if last and (row['before_hash'], row['before_version']) != (last['after_hash'], last['after_version']):
                conflicts.add(key)
            by_key[key] = (first, row)

        records = []
        plan = []
        for key, (first, last) in sorted(by_key.items(), key=lambda kv: kv[0][1]):
            project_id, path = key
            root = Path(self.router.projects.get(project_id)['root']).resolve()
            target = None
            try:
                target = self.files.path(project_id, path)
                if target != root / path or version(target) != json.loads(last['after_version']) or target.stat().st_size > MAX_FILE:
                    conflicts.add(key)
                elif digest(target.read_bytes()) != last['after_hash']:
                    conflicts.add(key)
            except (APIError, OSError):
                conflicts.add(key)
            restore_diff = ''.join(difflib.unified_diff(
                last['after_text'].splitlines(True),
                first['before_text'].splitlines(True),
                fromfile='a/' + path,
                tofile='/dev/null' if first['before_hash'] is None else 'b/' + path,
            ))
            records.append({
                'project_id': project_id,
                'path': path,
                'action': 'delete' if first['before_hash'] is None else 'restore',
                'diff': redact(restore_diff[:24000]),
                'truncated': len(restore_diff) > 24000,
                'conflict': key in conflicts,
            })
            if key not in conflicts and target is not None:
                plan.append((target, first, last))

        token_seed = [chat['id'], message_id, chat['revision'], *[row['id'] for row in rows_all]]
        token = hashlib.sha256(json.dumps(token_seed).encode()).hexdigest()
        return {
            'idx': idx,
            'removed_messages': removed_messages,
            'runs_to_revert': runs_to_revert,
            'records': records,
            'plan': plan,
            'conflicts': conflicts,
            'preview_token': token,
        }

    def preview(self, chat_id, message_id):
        chat = self.router.manager.server.vault.get(chat_id)
        data = self._plan_for_target(chat, message_id)
        has_files = bool(data['records'])
        can_restore_files = has_files and not data['conflicts']
        return {
            'chat_id': chat_id,
            'target_message_id': message_id,
            'revision': chat['revision'],
            'kept_count': data['idx'] + 1,
            'removed_count': len(data['removed_messages']),
            'removed_preview': [
                {'id': m['id'], 'role': m['role'], 'excerpt': (m.get('content') or '').strip()[:100]}
                for m in data['removed_messages'][:8]
            ],
            'files': data['records'],
            'has_files': has_files,
            'can_restore_files': can_restore_files,
            'run_ids': [r['id'] for r in data['runs_to_revert']],
            'preview_token': data['preview_token'],
        }

    def execute(self, body):
        chat_id = body.get('chat_id')
        message_id = body.get('message_id')
        mode = body.get('mode', 'both')
        token = body.get('preview_token')
        revision = body.get('revision')
        if not chat_id or not message_id:
            raise APIError('되돌릴 대화와 메시지를 선택하세요.')
        if mode not in VALID_MODES:
            raise APIError('되돌리기 모드를 확인하세요. (both, code_only, chat_only)')

        with self.router.manager.server.state_lock, ExitStack() as stack:
            if chat_id in self.router.manager.server.active_chats or any(r['chat_id'] == chat_id for r in self.store.active()):
                raise APIError('작업이 진행 중일 때는 되돌릴 수 없습니다.', 409)
            chat = self.router.manager.server.vault.get(chat_id)
            if revision is not None and chat['revision'] != revision:
                raise APIError('대화가 변경됐습니다. 되돌리기 미리보기를 다시 확인하세요.', 409)
            data = self._plan_for_target(chat, message_id)
            if token and token != data['preview_token']:
                raise APIError('미리보기가 오래됐습니다. 다시 확인하세요.', 409)

            restored_paths = []
            if mode in ('both', 'code_only') and data['records']:
                if data['conflicts']:
                    raise APIError('이후 외부에서 변경된 파일이 있어 파일을 안전하게 되돌릴 수 없습니다. "대화만 되돌리기"를 선택하거나 파일을 먼저 정리하세요.', 409)
                # Ensure no overlapping active project run
                affected_roots = {
                    Path(self.router.projects.get(r['project_id'])['root']).resolve()
                    for r in data['runs_to_revert'] if r.get('project_id')
                }
                for candidate in self.store.active():
                    if not candidate['project_id']:
                        continue
                    cand_root = Path(self.router.projects.get(candidate['project_id'])['root']).resolve()
                    if any(cand_root.is_relative_to(r) or r.is_relative_to(cand_root) for r in affected_roots):
                        raise APIError('관련 작업 폴더에서 실행 중인 작업이 있습니다.', 409)
                targets = sorted({target for target, _, _ in data['plan']})
                for target in targets:
                    stack.enter_context(self.files.file_lock(target))
                staged = []
                applied = []
                try:
                    for target, first, last in data['plan']:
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
                    stamp = now()
                    with self.store.connect() as db:
                        for r in data['runs_to_revert']:
                            db.execute('INSERT OR IGNORE INTO checkpoint_restores VALUES(?,?)', (r['id'], stamp))
                    restored_paths = [rec['path'] for rec in data['records']]
                except (APIError, OSError, sqlite3.Error):
                    for target, expected, rollback in reversed(applied):
                        if version(target) == expected:
                            os.replace(rollback, target)
                    raise
            elif mode == 'code_only' and not data['records']:
                raise APIError('선택한 시점 이후에 되돌릴 파일 변경 기록이 없습니다.', 404)

            updated_chat = chat
            removed_count = 0
            if mode in ('both', 'chat_only'):
                removed_count = len(data['removed_messages'])
                if removed_count > 0:
                    chat['messages'] = chat['messages'][:data['idx'] + 1]
                    updated_chat, _ = self.router.manager.server.vault.save(chat)
                    # Clear manual compaction if its cutoff message was dropped
                    comp = self.store.latest_compaction(chat_id)
                    if comp and comp.get('cutoff_message_id'):
                        kept_ids = {m['id'] for m in updated_chat['messages']}
                        if comp['cutoff_message_id'] not in kept_ids:
                            self.store.delete_compactions(chat_id)

            return {
                'ok': True,
                'mode': mode,
                'chat': updated_chat,
                'removed_messages': removed_count,
                'restored_files': restored_paths,
            }
