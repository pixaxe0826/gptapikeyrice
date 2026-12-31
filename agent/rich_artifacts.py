"""Versioned rich side-pane artifacts (Markdown, Mermaid, HTML, SVG, Code)."""
from uuid import uuid4

from provider import APIError
from .files import redact
from .store import now

S = {'type': 'string'}
VALID_KINDS = ('markdown', 'mermaid', 'html', 'svg', 'code')
MAX_CONTENT_CHARS = 500_000

ARTIFACT_TOOLS = [
    {
        'type': 'function',
        'name': 'create_artifact',
        'description': (
            'Create a standalone versioned artifact shown in the side Artifact pane '
            '(e.g. architecture Mermaid diagram, interactive HTML/CSS/JS widget, SVG, Markdown report/plan, or code file). '
            'Returns artifact_id for future updates.'
        ),
        'strict': True,
        'parameters': {
            'type': 'object',
            'properties': {
                'title': S,
                'kind': {'type': 'string', 'enum': list(VALID_KINDS)},
                'content': S,
                'language': S,
            },
            'required': ['title', 'kind', 'content', 'language'],
            'additionalProperties': False,
        },
    },
    {
        'type': 'function',
        'name': 'update_artifact',
        'description': 'Save a new version of an existing artifact created earlier in this chat or project.',
        'strict': True,
        'parameters': {
            'type': 'object',
            'properties': {
                'artifact_id': S,
                'title': S,
                'content': S,
                'note': S,
            },
            'required': ['artifact_id', 'title', 'content', 'note'],
            'additionalProperties': False,
        },
    },
]


class RichArtifacts:
    """Durable SQLite store for side-pane artifacts with version history."""

    def __init__(self, router):
        self.router = router
        self.store = router.store

    def create(self, *, title, kind, content, language='', chat_id=None, project_id=None, run_id=None):
        if not isinstance(title, str) or not 1 <= len(title.strip()) <= 160:
            raise APIError('아티팩트 제목은 1~160자여야 합니다.')
        if kind not in VALID_KINDS:
            raise APIError('지원하지 않는 아티팩트 형식입니다: ' + str(kind))
        if not isinstance(content, str) or not content.strip():
            raise APIError('아티팩트 내용을 입력하세요.')
        if len(content) > MAX_CONTENT_CHARS:
            raise APIError('아티팩트 크기 한도(500 KB)를 초과했습니다.', 413)
        language = (language or '').strip()[:40] if isinstance(language, str) else ''
        clean_title = redact(title.strip())
        clean_content = redact(content)
        artifact_id = str(uuid4())
        stamp = now()
        with self.store.connect() as db:
            db.execute(
                '''INSERT INTO rich_artifacts
                   (id, chat_id, project_id, run_id, title, kind, language, current_version, created_at, updated_at)
                   VALUES(?,?,?,?,?,?,?,1,?,?)''',
                (artifact_id, chat_id, project_id, run_id, clean_title, kind, language, stamp, stamp),
            )
            db.execute(
                '''INSERT INTO rich_artifact_versions(artifact_id, version, content, note, created_at)
                   VALUES(?,1,?,'초기 버전',?)''',
                (artifact_id, clean_content, stamp),
            )
        summary = {
            'id': artifact_id, 'chat_id': chat_id, 'project_id': project_id, 'run_id': run_id,
            'title': clean_title, 'kind': kind, 'language': language,
            'current_version': 1, 'created_at': stamp, 'updated_at': stamp,
        }
        if run_id:
            self.store.event(run_id, 'artifact.updated', {**summary, 'action': 'created'})
        return summary

    def update(self, artifact_id, *, content, title=None, note='', run_id=None):
        if not isinstance(content, str) or not content.strip():
            raise APIError('아티팩트 내용을 입력하세요.')
        if len(content) > MAX_CONTENT_CHARS:
            raise APIError('아티팩트 크기 한도(500 KB)를 초과했습니다.', 413)
        clean_content = redact(content)
        clean_note = redact((note or '').strip())[:240]
        stamp = now()
        with self.store.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            row = db.execute('SELECT * FROM rich_artifacts WHERE id=?', (artifact_id,)).fetchone()
            if not row:
                raise APIError('아티팩트를 찾을 수 없습니다.', 404)
            next_version = int(row['current_version']) + 1
            next_title = redact(title.strip())[:160] if isinstance(title, str) and title.strip() else row['title']
            db.execute(
                'UPDATE rich_artifacts SET title=?, current_version=?, updated_at=? WHERE id=?',
                (next_title, next_version, stamp, artifact_id),
            )
            db.execute(
                '''INSERT INTO rich_artifact_versions(artifact_id, version, content, note, created_at)
                   VALUES(?,?,?,?,?)''',
                (artifact_id, next_version, clean_content, clean_note, stamp),
            )
        summary = {
            'id': artifact_id, 'chat_id': row['chat_id'], 'project_id': row['project_id'],
            'run_id': run_id or row['run_id'], 'title': next_title, 'kind': row['kind'],
            'language': row['language'], 'current_version': next_version,
            'created_at': row['created_at'], 'updated_at': stamp,
        }
        if run_id:
            self.store.event(run_id, 'artifact.updated', {**summary, 'action': 'updated'})
        return summary

    def listing(self, *, chat_id=None, project_id=None, limit=80):
        with self.store.connect() as db:
            if chat_id and project_id:
                rows = db.execute(
                    '''SELECT * FROM rich_artifacts
                       WHERE chat_id=? OR project_id=?
                       ORDER BY CASE WHEN chat_id=? THEN 0 ELSE 1 END, updated_at DESC LIMIT ?''',
                    (chat_id, project_id, chat_id, limit),
                ).fetchall()
            elif chat_id:
                rows = db.execute(
                    'SELECT * FROM rich_artifacts WHERE chat_id=? ORDER BY updated_at DESC LIMIT ?',
                    (chat_id, limit),
                ).fetchall()
            elif project_id:
                rows = db.execute(
                    'SELECT * FROM rich_artifacts WHERE project_id=? ORDER BY updated_at DESC LIMIT ?',
                    (project_id, limit),
                ).fetchall()
            else:
                rows = db.execute(
                    'SELECT * FROM rich_artifacts ORDER BY updated_at DESC LIMIT ?',
                    (limit,),
                ).fetchall()
        return [dict(r) for r in rows]

    def get(self, artifact_id, version=None):
        with self.store.connect() as db:
            row = db.execute('SELECT * FROM rich_artifacts WHERE id=?', (artifact_id,)).fetchone()
            if not row:
                raise APIError('아티팩트를 찾을 수 없습니다.', 404)
            target_v = int(version) if version is not None else int(row['current_version'])
            ver = db.execute(
                'SELECT * FROM rich_artifact_versions WHERE artifact_id=? AND version=?',
                (artifact_id, target_v),
            ).fetchone()
            if not ver:
                raise APIError('요청한 아티팩트 버전을 찾을 수 없습니다.', 404)
            versions = db.execute(
                'SELECT version, note, created_at FROM rich_artifact_versions WHERE artifact_id=? ORDER BY version DESC',
                (artifact_id,),
            ).fetchall()
        return {
            **dict(row),
            'version': int(ver['version']),
            'content': ver['content'],
            'note': ver['note'],
            'version_created_at': ver['created_at'],
            'versions': [dict(v) for v in versions],
        }

    def delete(self, artifact_id):
        with self.store.connect() as db:
            deleted = db.execute('DELETE FROM rich_artifacts WHERE id=?', (artifact_id,)).rowcount
            db.execute('DELETE FROM rich_artifact_versions WHERE artifact_id=?', (artifact_id,))
        if not deleted:
            raise APIError('아티팩트를 찾을 수 없습니다.', 404)
        return {'ok': True, 'id': artifact_id}

    def execute_tool(self, name, args, run):
        if name == 'create_artifact':
            item = self.create(
                title=args['title'],
                kind=args['kind'],
                content=args['content'],
                language=args.get('language', ''),
                chat_id=run.get('chat_id'),
                project_id=run.get('project_id'),
                run_id=run.get('id'),
            )
            return {
                'artifact_id': item['id'],
                'title': item['title'],
                'kind': item['kind'],
                'version': item['current_version'],
            }
        if name == 'update_artifact':
            item = self.update(
                args['artifact_id'],
                content=args['content'],
                title=args.get('title'),
                note=args.get('note', ''),
                run_id=run.get('id'),
            )
            return {
                'artifact_id': item['id'],
                'title': item['title'],
                'kind': item['kind'],
                'version': item['current_version'],
            }
        raise APIError('알 수 없는 아티팩트 도구입니다: ' + name)

    def sandbox_html(self, artifact_id, version=None):
        item = self.get(artifact_id, version=version)
        if item['kind'] != 'html':
            raise APIError('HTML 아티팩트만 샌드박스 미리보기를 지원합니다.', 400)
        return item['content']
