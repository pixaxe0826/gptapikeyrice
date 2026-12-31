"""First-class chat file attachments stored independently of user prompt text.

Files attached in the composer are persisted under <data_dir>/agent/attachments/<id>/<name>
and referenced by lightweight metadata on chat messages so raw file contents are NEVER pasted
into the input textarea or user chat bubbles, while models still receive the full content
(text/Markdown/code, extracted PDF/DOCX/HWPX documents, or native multimodal images).
"""
import base64
from datetime import datetime, timezone
import mimetypes
import os
from pathlib import Path
import re
import shutil
import threading
import time
from uuid import UUID, uuid4

from provider import APIError
from .files import redact, secret_name, stage_file
from .store import now

MAX_ATTACHMENT_BYTES = 4_000_000
MAX_ATTACHMENTS_PER_MESSAGE = 10
MAX_INLINE_TEXT_CHARS = 120_000
MAX_PREVIEW_CHARS = 64_000

IMAGE_MIMES = {
    '.png': 'image/png',
    '.jpg': 'image/jpeg',
    '.jpeg': 'image/jpeg',
    '.webp': 'image/webp',
    '.gif': 'image/gif',
}
DOCUMENT_SUFFIXES = {'.pdf', '.docx', '.hwpx'}
LANG_ALIASES = {
    '.py': 'python', '.js': 'javascript', '.mjs': 'javascript', '.ts': 'typescript',
    '.tsx': 'tsx', '.jsx': 'jsx', '.sh': 'bash', '.bash': 'bash', '.zsh': 'bash',
    '.md': 'markdown', '.markdown': 'markdown', '.json': 'json', '.yml': 'yaml',
    '.yaml': 'yaml', '.toml': 'toml', '.xml': 'xml', '.html': 'html', '.htm': 'html',
    '.css': 'css', '.sql': 'sql', '.rs': 'rust', '.go': 'go', '.java': 'java',
    '.kt': 'kotlin', '.c': 'c', '.cpp': 'cpp', '.h': 'c', '.cs': 'csharp',
    '.rb': 'ruby', '.php': 'php', '.swift': 'swift', '.csv': 'csv', '.txt': 'text',
}

DDL = '''
CREATE TABLE IF NOT EXISTS chat_attachments(
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    size INTEGER NOT NULL,
    mime TEXT NOT NULL,
    kind TEXT NOT NULL,
    path TEXT NOT NULL,
    created_at TEXT NOT NULL
);
'''


def _safe_filename(name):
    if not isinstance(name, str):
        raise APIError('첨부 파일 이름을 확인하세요.')
    leaf = name.replace('\\', '/').split('/')[-1].strip()
    leaf = re.sub(r'[\x00-\x1f\x7f]+', '', leaf)
    if not leaf or leaf in ('.', '..'):
        raise APIError('첨부 파일 이름을 확인하세요.')
    if len(leaf) > 200:
        stem, dot, ext = leaf.rpartition('.')
        leaf = (stem[:180] + dot + ext[:16]) if dot else leaf[:200]
    if secret_name(leaf):
        raise APIError('인증·비밀 파일(.env, 키 파일 등)은 첨부할 수 없습니다.', 403)
    return leaf


def _classify(name, data, supplied_mime=''):
    suffix = Path(name).suffix.lower()
    if suffix in IMAGE_MIMES:
        return 'image', IMAGE_MIMES[suffix]
    if suffix in DOCUMENT_SUFFIXES:
        guessed = mimetypes.guess_type(name)[0] or 'application/octet-stream'
        return 'document', guessed
    if b'\0' not in data[:16384]:
        try:
            data.decode('utf-8-sig')
            mime = supplied_mime if isinstance(supplied_mime, str) and supplied_mime.startswith('text/') else (
                mimetypes.guess_type(name)[0] or 'text/plain'
            )
            return 'text', mime
        except UnicodeDecodeError:
            pass
    mime = supplied_mime if isinstance(supplied_mime, str) and '/' in supplied_mime and len(supplied_mime) <= 120 else (
        mimetypes.guess_type(name)[0] or 'application/octet-stream'
    )
    return 'binary', mime


def _fence_for(text):
    longest = max((len(m.group(0)) for m in re.finditer(r'`+', text)), default=2)
    return '`' * max(3, longest + 1)


def _extract_document_text(path):
    try:
        from integrations.hallucheck.documents import load_document
        doc = load_document(path)
        chunks = [c.text for c in getattr(doc, 'chunks', []) if getattr(c, 'text', '').strip()]
        return '\n\n'.join(chunks)
    except Exception:
        return ''


class AttachmentStore:
    def __init__(self, store, data_dir):
        self.store = store
        self.root = (Path(data_dir).resolve() / 'agent' / 'attachments')
        self.root.mkdir(parents=True, exist_ok=True)
        self.lock = threading.RLock()
        self._last_gc = 0.0
        with self.store.connect() as db:
            db.executescript(DDL)

    def save(self, body):
        if not isinstance(body, dict):
            raise APIError('첨부 요청 형식을 확인하세요.')
        name = _safe_filename(body.get('name'))
        raw_b64 = body.get('data')
        if not isinstance(raw_b64, str):
            raise APIError('첨부 파일 데이터가 필요합니다.')
        try:
            data = base64.b64decode(raw_b64, validate=True)
        except (ValueError, TypeError):
            raise APIError('첨부 파일 인코딩이 올바르지 않습니다.') from None
        if len(data) > MAX_ATTACHMENT_BYTES:
            raise APIError('파일당 첨부 한도는 4 MB입니다.', 413)
        kind, mime = _classify(name, data, body.get('mime', ''))
        att_id = str(uuid4())
        folder = self.root / att_id
        folder.mkdir(parents=True, exist_ok=True)
        target = folder / name
        temp = None
        try:
            temp = stage_file(target, data)
            os.replace(temp, target)
        finally:
            if temp and temp.exists():
                temp.unlink(missing_ok=True)
        stamp = now()
        with self.store.connect() as db:
            db.execute(
                'INSERT INTO chat_attachments(id, name, size, mime, kind, path, created_at) VALUES(?,?,?,?,?,?,?)',
                (att_id, name, len(data), mime, kind, str(target), stamp),
            )
        return {
            'id': att_id,
            'name': name,
            'size': len(data),
            'mime': mime,
            'kind': kind,
            'created_at': stamp,
        }

    def _row(self, attachment_id):
        try:
            att_id = str(UUID(str(attachment_id)))
        except (ValueError, TypeError, AttributeError):
            raise APIError('첨부 파일 ID를 확인하세요.') from None
        with self.store.connect() as db:
            row = db.execute('SELECT * FROM chat_attachments WHERE id=?', (att_id,)).fetchone()
        if not row:
            raise APIError('첨부 파일을 찾을 수 없습니다.', 404)
        return dict(row)

    def read_bytes(self, attachment_id):
        row = self._row(attachment_id)
        target = Path(row['path']).resolve()
        if not target.is_relative_to(self.root) or not target.is_file():
            raise APIError('첨부 파일 원본을 찾을 수 없습니다.', 404)
        meta = {k: row[k] for k in ('id', 'name', 'size', 'mime', 'kind', 'created_at')}
        return meta, target.read_bytes()

    def preview(self, attachment_id):
        meta, data = self.read_bytes(attachment_id)
        if meta['kind'] == 'image':
            return {'attachment': meta, 'image': True, 'binary': False, 'text': '', 'truncated': False}
        if meta['kind'] == 'text':
            text = redact(data.decode('utf-8-sig', errors='replace').replace('\r\n', '\n'))
            return {
                'attachment': meta,
                'image': False,
                'binary': False,
                'text': text[:MAX_PREVIEW_CHARS],
                'truncated': len(text) > MAX_PREVIEW_CHARS,
            }
        if meta['kind'] == 'document':
            row = self._row(attachment_id)
            extracted = redact(_extract_document_text(Path(row['path'])))
            if extracted.strip():
                return {
                    'attachment': meta,
                    'image': False,
                    'binary': False,
                    'text': extracted[:MAX_PREVIEW_CHARS],
                    'truncated': len(extracted) > MAX_PREVIEW_CHARS,
                }
            return {
                'attachment': meta,
                'image': False,
                'binary': True,
                'text': '',
                'truncated': False,
                'note': '문서 텍스트를 미리 추출할 수 없습니다. 다운로드하여 확인하세요.',
            }
        return {
            'attachment': meta,
            'image': False,
            'binary': True,
            'text': '',
            'truncated': False,
            'note': '바이너리 파일은 미리보기를 지원하지 않습니다. 다운로드하여 확인하세요.',
        }

    def render_text_bundle(self, content, attachments):
        """Build model-facing text and optional image parts for a user message with attachments."""
        text_parts = []
        base = (content or '').strip()
        if base:
            text_parts.append(base)
        image_parts = []
        for ref in (attachments or [])[:MAX_ATTACHMENTS_PER_MESSAGE]:
            att_id = ref.get('id') if isinstance(ref, dict) else None
            if not att_id:
                continue
            try:
                meta, data = self.read_bytes(att_id)
            except APIError:
                name = (ref.get('name') or 'attachment') if isinstance(ref, dict) else 'attachment'
                text_parts.append(f'[첨부 파일 누락: {name}]')
                continue
            name = meta['name']
            size = meta['size']
            if meta['kind'] == 'text':
                decoded = redact(data.decode('utf-8-sig', errors='replace').replace('\r\n', '\n'))
                truncated = len(decoded) > MAX_INLINE_TEXT_CHARS
                body = decoded[:MAX_INLINE_TEXT_CHARS]
                lang = LANG_ALIASES.get(Path(name).suffix.lower(), 'text')
                fence = _fence_for(body)
                note = ' (일부 생략됨)' if truncated else ''
                text_parts.append(
                    f'[첨부 파일: {name} · {size:,} bytes{note}]\n{fence}{lang}\n{body}'
                    + ('' if body.endswith('\n') else '\n')
                    + fence
                )
            elif meta['kind'] == 'document':
                row = self._row(att_id)
                extracted = redact(_extract_document_text(Path(row['path'])))
                if extracted.strip():
                    truncated = len(extracted) > MAX_INLINE_TEXT_CHARS
                    body = extracted[:MAX_INLINE_TEXT_CHARS]
                    note = ' (일부 생략됨)' if truncated else ''
                    text_parts.append(f'[첨부 문서: {name} · {size:,} bytes{note}]\n{body}')
                else:
                    text_parts.append(f'[첨부 문서: {name} · {size:,} bytes · 텍스트를 자동 추출할 수 없는 문서입니다]')
            elif meta['kind'] == 'image':
                text_parts.append(f'[첨부 이미지: {name} · {size:,} bytes]')
                image_parts.append({
                    'type': 'input_image',
                    'image_url': f"data:{meta['mime']};base64,{base64.b64encode(data).decode('ascii')}",
                    'detail': 'auto',
                })
            else:
                text_parts.append(f"[첨부 파일(바이너리): {name} · {size:,} bytes · {meta['mime']}]")
        combined_text = '\n\n'.join(text_parts)
        return combined_text, image_parts

    def delete(self, attachment_id):
        try:
            att_id = str(UUID(str(attachment_id)))
        except (ValueError, TypeError, AttributeError):
            raise APIError('첨부 파일 ID를 확인하세요.') from None
        with self.lock:
            with self.store.connect() as db:
                row = db.execute('SELECT path FROM chat_attachments WHERE id=?', (att_id,)).fetchone()
                if not row:
                    return {'ok': True, 'deleted': False}
                db.execute('DELETE FROM chat_attachments WHERE id=?', (att_id,))
            folder = (self.root / att_id).resolve()
            if folder.is_relative_to(self.root) and folder.exists():
                shutil.rmtree(folder, ignore_errors=True)
            return {'ok': True, 'deleted': True}

    def cleanup_orphans(self, vault, *, min_age_seconds=86400):
        """Delete attachments older than min_age_seconds not referenced by any chat or run."""
        cutoff = time.time() - max(0, float(min_age_seconds))
        with self.store.connect() as db:
            rows = db.execute('SELECT id, created_at FROM chat_attachments').fetchall()
        if not rows:
            return 0
        candidates = []
        for row in rows:
            try:
                ts = datetime.fromisoformat(row['created_at']).timestamp()
            except (ValueError, TypeError):
                ts = 0.0
            if ts <= cutoff:
                candidates.append(row['id'])
        if not candidates:
            return 0
        referenced = set()
        # Scan runs table config/history for any attachment UUID references.
        with self.store.connect() as db:
            for row in db.execute('SELECT config FROM runs'):
                raw = row['config'] or ''
                for cid in candidates:
                    if cid in raw:
                        referenced.add(cid)
        # Scan vault files (chats, history, trash) so no persisted chat ever loses an attachment.
        vault_root = getattr(vault, 'root', None)
        if vault_root and Path(vault_root).is_dir():
            remaining = [cid for cid in candidates if cid not in referenced]
            if remaining:
                for sub in ('chats', 'history', 'trash'):
                    folder = Path(vault_root) / sub
                    if not folder.is_dir():
                        continue
                    for path in folder.rglob('*'):
                        if not path.is_file():
                            continue
                        try:
                            text = path.read_text(encoding='utf-8', errors='ignore')
                        except OSError:
                            continue
                        for cid in remaining:
                            if cid in text:
                                referenced.add(cid)
                        remaining = [cid for cid in remaining if cid not in referenced]
                        if not remaining:
                            break
                    if not remaining:
                        break
        removed = 0
        for cid in candidates:
            if cid not in referenced:
                res = self.delete(cid)
                if res.get('deleted'):
                    removed += 1
        return removed

    def maybe_cleanup(self, vault, *, interval_seconds=600, min_age_seconds=86400):
        now_m = time.monotonic()
        if now_m - self._last_gc < interval_seconds:
            return 0
        self._last_gc = now_m
        try:
            return self.cleanup_orphans(vault, min_age_seconds=min_age_seconds)
        except Exception:
            return 0

    def build_model_message(self, role, content, attachments=None, *, multimodal=True):
        if role != 'user' or not attachments:
            return {'role': role, 'content': content}
        combined_text, image_parts = self.render_text_bundle(content, attachments)
        if not combined_text and not image_parts:
            return {'role': role, 'content': content}
        if multimodal and image_parts:
            parts = []
            if combined_text:
                parts.append({'type': 'input_text', 'text': combined_text})
            parts.extend(image_parts)
            return {'role': role, 'content': parts}
        return {'role': role, 'content': combined_text}
