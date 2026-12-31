"""Structured hunk-level diff parsing and safe single-hunk revert."""
import difflib
import re
from pathlib import Path

from provider import APIError
from .files import MAX_FILE, digest, redact

HUNK_HEADER_RE = re.compile(r'^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@(.*)$')


def parse_unified_diff(diff_text, *, default_path=None):
    """Parse a unified diff string into structured files -> hunks -> numbered lines."""
    if not diff_text or not diff_text.strip():
        return []
    files = []
    cur_file = None
    cur_hunk = None
    old_no = 0
    new_no = 0
    lines = diff_text.replace('\r\n', '\n').split('\n')

    def ensure_file(path):
        nonlocal cur_file, cur_hunk
        cur_file = {
            'path': path,
            'status': 'modified',
            'additions': 0,
            'deletions': 0,
            'hunks': [],
        }
        cur_hunk = None
        files.append(cur_file)

    i = 0
    while i < len(lines):
        line = lines[i]
        if line.startswith('diff --git '):
            parts = line.split(' ')
            b_path = parts[3][2:] if len(parts) >= 4 and parts[3].startswith('b/') else (default_path or 'unknown')
            ensure_file(b_path)
            i += 1
            continue
        if line.startswith('--- '):
            old_path = line[4:].split('\t', 1)[0].strip()
            next_line = lines[i + 1] if i + 1 < len(lines) else ''
            if next_line.startswith('+++ '):
                new_path = next_line[4:].split('\t', 1)[0].strip()
                clean_old = old_path[2:] if old_path.startswith('a/') else old_path
                clean_new = new_path[2:] if new_path.startswith('b/') else new_path
                resolved = clean_old if new_path == '/dev/null' else (clean_new or default_path or 'unknown')
                if cur_file is None or (cur_file['hunks'] and cur_file['path'] != resolved):
                    ensure_file(resolved)
                else:
                    cur_file['path'] = resolved
                if old_path == '/dev/null':
                    cur_file['status'] = 'added'
                elif new_path == '/dev/null':
                    cur_file['status'] = 'deleted'
                i += 2
                continue
        m = HUNK_HEADER_RE.match(line)
        if m:
            if cur_file is None:
                ensure_file(default_path or 'unknown')
            old_start = int(m.group(1))
            old_count = int(m.group(2)) if m.group(2) is not None else 1
            new_start = int(m.group(3))
            new_count = int(m.group(4)) if m.group(4) is not None else 1
            old_no = old_start
            new_no = new_start
            cur_hunk = {
                'index': len(cur_file['hunks']),
                'header': line,
                'old_start': old_start,
                'old_count': old_count,
                'new_start': new_start,
                'new_count': new_count,
                'lines': [],
            }
            cur_file['hunks'].append(cur_hunk)
            i += 1
            continue
        if cur_hunk is not None:
            if line.startswith('+') and not line.startswith('+++'):
                cur_hunk['lines'].append({'type': 'add', 'old_line': None, 'new_line': new_no, 'text': line[1:]})
                cur_file['additions'] += 1
                new_no += 1
            elif line.startswith('-') and not line.startswith('---'):
                cur_hunk['lines'].append({'type': 'del', 'old_line': old_no, 'new_line': None, 'text': line[1:]})
                cur_file['deletions'] += 1
                old_no += 1
            elif line.startswith(' '):
                cur_hunk['lines'].append({'type': 'context', 'old_line': old_no, 'new_line': new_no, 'text': line[1:]})
                old_no += 1
                new_no += 1
            elif line.startswith('\\ No newline'):
                cur_hunk['lines'].append({'type': 'meta', 'old_line': None, 'new_line': None, 'text': line})
        i += 1

    return [f for f in files if f['hunks']]


def _file_entry_from_texts(path, before_text, after_text, *, change_id=None, before_hash=None, after_hash=None, can_revert=True):
    from_name = '/dev/null' if before_hash is None and not before_text else ('a/' + path)
    to_name = 'b/' + path
    diff_text = ''.join(difflib.unified_diff(
        (before_text or '').splitlines(True),
        (after_text or '').splitlines(True),
        fromfile=from_name,
        tofile=to_name,
        n=3,
    ))
    parsed = parse_unified_diff(redact(diff_text), default_path=path)
    if not parsed:
        return None
    entry = parsed[0]
    entry['change_id'] = change_id
    entry['can_revert_hunk'] = bool(can_revert)
    if before_hash is None:
        entry['status'] = 'added'
    return entry


class DiffReview:
    """Provides structured hunk diffs and safe single-hunk revert against project files."""

    def __init__(self, router):
        self.router = router
        self.files = router.files
        self.store = router.store

    def inspect(self, *, project_id=None, run_id=None, change_id=None, source='changes'):
        if change_id:
            with self.store.connect() as db:
                row = db.execute('SELECT * FROM file_changes WHERE id=?', (change_id,)).fetchone()
            if not row:
                raise APIError('변경 기록을 찾을 수 없습니다.', 404)
            project_id = row['project_id']
            can_revert = self._matches_disk(project_id, row['path'], row['after_hash'])
            entry = _file_entry_from_texts(
                row['path'], row['before_text'], row['after_text'],
                change_id=row['id'], before_hash=row['before_hash'], after_hash=row['after_hash'],
                can_revert=can_revert,
            )
            return {'project_id': project_id, 'source': 'change', 'files': [entry] if entry else []}

        if not project_id:
            raise APIError('프로젝트를 선택하세요.')
        self.router.projects.get(project_id)

        if source == 'git':
            from uuid import uuid4
            git_out = self.router.git.execute('git_diff', {'stat': False}, {'id': 'manual:review:' + str(uuid4()), 'project_id': project_id})
            raw = git_out.get('stdout') or git_out.get('diff') or ''
            parsed = parse_unified_diff(redact(raw))
            for entry in parsed:
                entry['change_id'] = None
                entry['can_revert_hunk'] = entry['status'] != 'deleted'
            return {'project_id': project_id, 'source': 'git', 'files': parsed}

        # Aggregate changes for a run (or recent changes in project)
        with self.store.connect() as db:
            if run_id:
                rows = db.execute(
                    'SELECT * FROM file_changes WHERE project_id=? AND run_id=? ORDER BY rowid ASC',
                    (project_id, run_id),
                ).fetchall()
            else:
                # Latest run with changes in this project, or latest 20 file_changes
                latest_run = db.execute(
                    'SELECT run_id FROM file_changes WHERE project_id=? AND run_id IS NOT NULL ORDER BY rowid DESC LIMIT 1',
                    (project_id,),
                ).fetchone()
                if latest_run and latest_run['run_id']:
                    rows = db.execute(
                        'SELECT * FROM file_changes WHERE project_id=? AND run_id=? ORDER BY rowid ASC',
                        (project_id, latest_run['run_id']),
                    ).fetchall()
                else:
                    rows = db.execute(
                        'SELECT * FROM file_changes WHERE project_id=? ORDER BY rowid DESC LIMIT 20',
                        (project_id,),
                    ).fetchall()
                    rows = list(reversed(rows))

        by_path = {}
        for row in rows:
            first, _ = by_path.get(row['path'], (row, None))
            by_path[row['path']] = (first, row)

        files = []
        for path, (first, last) in sorted(by_path.items()):
            # Compare against current disk if modified after change or live view
            can_revert = self._matches_disk(project_id, path, last['after_hash'])
            entry = _file_entry_from_texts(
                path, first['before_text'], last['after_text'],
                change_id=last['id'], before_hash=first['before_hash'], after_hash=last['after_hash'],
                can_revert=can_revert,
            )
            if entry:
                files.append(entry)
        return {'project_id': project_id, 'source': 'changes', 'run_id': run_id, 'files': files}

    def _matches_disk(self, project_id, path, expected_hash):
        try:
            target = self.files.path(project_id, path)
            if not target.is_file() or target.stat().st_size > MAX_FILE:
                return False
            return digest(target.read_bytes()) == expected_hash
        except (APIError, OSError):
            return False

    def revert_hunk(self, body):
        """Safely revert one specific hunk on disk and record the new file change."""
        project_id = body.get('project_id')
        path = body.get('path')
        hunk = body.get('hunk')
        if not project_id or not isinstance(path, str) or not isinstance(hunk, dict):
            raise APIError('되돌릴 Hunk 정보를 확인하세요.')
        hunk_lines = hunk.get('lines')
        if not isinstance(hunk_lines, list) or not hunk_lines:
            raise APIError('Hunk 줄 목록이 비어 있습니다.')

        # Build the exact post-change snippet (context + add) and pre-change snippet (context + del)
        after_seq = [item['text'] for item in hunk_lines if item.get('type') in ('context', 'add')]
        before_seq = [item['text'] for item in hunk_lines if item.get('type') in ('context', 'del')]
        new_start = int(hunk.get('new_start') or 1)

        target = self.files.path(project_id, path)
        if not target.is_file():
            raise APIError('대상 파일이 디스크에 없습니다.', 404)

        with self.files.file_lock(target):
            raw_bytes = target.read_bytes()
            if len(raw_bytes) > MAX_FILE:
                raise APIError('파일 크기 한도를 초과했습니다.', 413)
            if b'\0' in raw_bytes:
                raise APIError('바이너리 파일은 Hunk 단위로 되돌릴 수 없습니다.')
            expected_hash = digest(raw_bytes)
            text = raw_bytes.decode('utf-8-sig').replace('\r\n', '\n')
            had_trailing_nl = text.endswith('\n')
            disk_lines = text.splitlines()

            match_idx = self._locate_hunk(disk_lines, after_seq, new_start)
            if match_idx is None:
                raise APIError('파일이 이미 변경되어 이 Hunk를 안전하게 되돌릴 수 없습니다. 최신 Diff를 새로고침하세요.', 409)

            updated_lines = disk_lines[:match_idx] + before_seq + disk_lines[match_idx + len(after_seq):]
            updated_text = '\n'.join(updated_lines) + ('\n' if updated_lines and had_trailing_nl else '')
            receipt = self.files.write(project_id, path, updated_text, expected_hash=expected_hash)
            return {
                'ok': True,
                'path': receipt['path'],
                'change_id': receipt['change_id'],
                'content_hash': receipt['content_hash'],
            }

    @staticmethod
    def _locate_hunk(disk_lines, after_seq, new_start):
        """Find the exact start index (0-based) where after_seq matches disk_lines."""
        if not after_seq:
            # Pure deletion hunk: insert back at new_start (1-based)
            pos = max(0, min(len(disk_lines), new_start))
            return pos
        n = len(after_seq)
        preferred = max(0, new_start - 1)
        if preferred + n <= len(disk_lines) and disk_lines[preferred:preferred + n] == after_seq:
            return preferred
        matches = [
            idx for idx in range(0, len(disk_lines) - n + 1)
            if disk_lines[idx:idx + n] == after_seq
        ]
        if len(matches) == 1:
            return matches[0]
        if matches:
            # Choose closest to expected line number only if uniquely closest
            matches.sort(key=lambda idx: abs(idx - preferred))
            if len(matches) == 1 or abs(matches[0] - preferred) < abs(matches[1] - preferred):
                return matches[0]
        return None
