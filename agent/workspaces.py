"""User-selected project roots, distinct from the application's private data."""
import json
from pathlib import Path
import re
from uuid import UUID, uuid4, uuid5, NAMESPACE_URL

from provider import APIError
from .store import encode, now
from .policy import Policy, rules


EXECUTION_DEFAULTS = {
    'commands': True, 'internet': True, 'git_push': False, 'memory': True,
    'max_steps': 40, 'auto_continue': True, 'max_total_steps': 200, 'context_chars': None,
    'max_cost_usd': None,
    'unattended': False, 'check_command': [], 'backend': 'local',
    'container_image': 'python:3.12-bookworm', 'hooks': {}, 'evidence_level': 'auto', 'repo_map_tokens': 1024,
}


def automatic_name(title):
    title = ' '.join(title.split()) or '새 프로젝트'
    return title[:35].rstrip() + '…' if len(title) > 36 else title


def execution_changes(body):
    if not isinstance(body, dict):
        raise APIError('실행 설정을 확인하세요.')
    config = {}
    for key in ('commands', 'internet', 'git_push', 'memory', 'auto_continue', 'unattended'):
        if key in body:
            if type(body[key]) is not bool:
                raise APIError('실행 권한 값을 확인하세요.')
            config[key] = body[key]
    for key, low, high in [('max_steps', 1, 100), ('max_total_steps', 1, 1000), ('context_chars', 10000, 800000), ('repo_map_tokens', 128, 4096)]:
        if key in body:
            value=body[key]
            if key == 'context_chars' and value is None:
                config[key] = None
                continue
            if type(value) is not int or not low <= value <= high:
                raise APIError('작업 한도를 확인하세요.')
            config[key] = value
    if 'max_cost_usd' in body:
        value = body['max_cost_usd']
        if value is None or value == '':
            config['max_cost_usd'] = None
        else:
            if type(value) not in (int, float) or not 0.01 <= float(value) <= 10000.0:
                raise APIError('비용 한도(USD)는 0.01~10000 사이의 숫자로 입력하세요.')
            config['max_cost_usd'] = round(float(value), 4)
    if 'evidence_level' in body:
        if body['evidence_level'] not in ('auto', 'strict'):
            raise APIError('근거 수준을 확인하세요.')
        config['evidence_level'] = body['evidence_level']
    if 'backend' in body:
        if body['backend'] not in ('local', 'container', 'sandbox'):
            raise APIError('실행 환경을 확인하세요.')
        config['backend'] = body['backend']
    if 'container_image' in body:
        from .backend import validate_image
        config['container_image'] = validate_image(body['container_image'])
    if 'hooks' in body:
        from .hooks import validate_hooks
        config['hooks'] = validate_hooks(body['hooks'])
    if 'workers' in body:
        from .workers import checked_settings
        config['workers'] = checked_settings(body['workers'])
    if 'check_command' in body:
        from .checks import validate_command
        config['check_command'] = validate_command(body['check_command'])
    return config


def execution_config(raw, defaults=None):
    stored = json.loads(raw)
    defaults = defaults or {}
    merged = EXECUTION_DEFAULTS | defaults | {'permission_rules': [], 'sandbox_read_paths': []} | stored
    if 'workers' in defaults or 'workers' in stored:
        merged['workers'] = defaults.get('workers',{}) | stored.get('workers',{})
    return merged


class Workspaces:
    def __init__(self, store, data_dir, app_root):
        self.store=store
        self.policy = Policy(data_dir)
        self.home=Path(data_dir).resolve()/'workspaces'
        self.home.mkdir(parents=True,exist_ok=True)
        self.private=Path(data_dir).resolve()
        self.app_root=Path(app_root).resolve()
        with self.store.connect() as db:db.execute('CREATE TABLE IF NOT EXISTS chat_projects(chat_id TEXT PRIMARY KEY,project_id TEXT)')
        with self.store.connect() as db:
            db.execute('CREATE TABLE IF NOT EXISTS project_details(project_id TEXT PRIMARY KEY,description TEXT,instructions TEXT,version INTEGER,listed INTEGER,updated_at TEXT)')

    def unpack(self, row, db, defaults):
        value = dict(row)
        value['config'] = execution_config(value['config'], defaults)
        value['description']=value.get('description') or '';value['instructions']=value.get('instructions') or ''
        value['details_version']=value.get('details_version') or 0
        if value.get('listed') is None:
            members=[r[0] for r in db.execute('SELECT chat_id FROM chat_projects WHERE project_id=?',(value['id'],))]
            value['listed']=not any(value['id']==str(uuid5(NAMESPACE_URL,'gpt-local-chat:'+chat)) for chat in members)
        value['listed']=bool(value['listed'])
        return value

    def get(self, project_id):
        try: project_id=str(UUID(project_id))
        except (ValueError, TypeError, AttributeError): raise APIError('프로젝트 ID를 확인하세요.') from None
        with self.store.connect() as db:
            row=db.execute('SELECT p.*,d.description,d.instructions,d.version AS details_version,d.listed FROM projects p LEFT JOIN project_details d ON d.project_id=p.id WHERE p.id=?',(project_id,)).fetchone()
            if not row: raise APIError('프로젝트를 찾을 수 없습니다.',404)
            return self.unpack(row, db, self.policy.execution())

    def all(self):
        with self.store.connect() as db:
            rows=db.execute('SELECT p.*,d.description,d.instructions,d.version AS details_version,d.listed FROM projects p LEFT JOIN project_details d ON d.project_id=p.id ORDER BY p.created_at DESC').fetchall()
            defaults = self.policy.execution()
            return [self.unpack(row, db, defaults) for row in rows]

    def create(self, name='새 프로젝트', root=None, project_id=None,description='',instructions='',listed=True):
        if not isinstance(name,str) or not name.strip() or len(name)>120: raise APIError('프로젝트 이름을 확인하세요.')
        self.check_details(description,instructions)
        project_id=str(UUID(project_id)) if project_id else str(uuid4())
        managed=not root
        if managed:
            path=self.home/project_id
        else:
            if not isinstance(root,str) or len(root)>4096: raise APIError('작업 폴더를 확인하세요.')
            path=Path(root).expanduser().resolve()
            if path==self.private or self.private.is_relative_to(path) or path.is_relative_to(self.private):
                # Managed roots are intentionally below data/workspaces; arbitrary data paths are not.
                raise APIError('앱의 데이터·키 저장 폴더는 작업 폴더로 선택할 수 없습니다.')
            if path==self.app_root or self.app_root.is_relative_to(path) or path.is_relative_to(self.app_root):
                raise APIError('앱 자체 폴더 대신 별도의 프로젝트 폴더를 선택하세요.')
        path.mkdir(parents=True,exist_ok=True)
        path=path.resolve()
        if not path.is_dir(): raise APIError('작업 폴더가 디렉터리가 아닙니다.')
        config = {'managed': managed}
        with self.store.connect() as db:
            inserted=db.execute('INSERT OR IGNORE INTO projects VALUES(?,?,?,?,?)',(project_id,name.strip(),str(path),encode(config),now())).rowcount
            if inserted:db.execute('INSERT INTO project_details VALUES(?,?,?,?,?,?)',(project_id,description.strip(),instructions.strip(),1,int(listed),now()))
        return self.get(project_id)

    def for_chat(self, project_id, chat_id, title='새 프로젝트'):
        if project_id:
            project_id=self.get(project_id)['id']
            with self.store.connect() as db:db.execute('INSERT OR REPLACE INTO chat_projects VALUES(?,?)',(chat_id,project_id))
            return project_id
        with self.store.connect() as db:linked=db.execute('SELECT project_id FROM chat_projects WHERE chat_id=?',(chat_id,)).fetchone()
        if linked:return self.get(linked['project_id'])['id']
        project_id=str(uuid5(NAMESPACE_URL,'gpt-local-chat:'+chat_id))
        try:self.get(project_id)
        except APIError as exc:
            if exc.status!=404: raise
            self.create(automatic_name(title),project_id=project_id,listed=False)
        with self.store.connect() as db:db.execute('INSERT OR REPLACE INTO chat_projects VALUES(?,?)',(chat_id,project_id))
        return project_id

    @staticmethod
    def check_details(description,instructions):
        from .files import redact
        for value,limit in ((description,2000),(instructions,12000)):
            if not isinstance(value,str) or len(value)>limit:raise APIError('프로젝트 설명·지침 길이를 확인하세요.')
            if redact(value)!=value:raise APIError('프로젝트 지침에 비밀값을 저장할 수 없습니다.')

    def update(self,project_id,name,description,instructions,expected_version):
        project=self.get(project_id);self.check_details(description,instructions)
        if not isinstance(name,str) or not name.strip() or len(name)>120:raise APIError('프로젝트 이름을 확인하세요.')
        with self.store.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            row=db.execute('SELECT version FROM project_details WHERE project_id=?',(project['id'],)).fetchone()
            version=row[0] if row else 0
            if expected_version!=version:raise APIError('프로젝트 설정이 변경됐습니다. 다시 불러오세요.',409)
            db.execute('UPDATE projects SET name=? WHERE id=?',(name.strip(),project['id']))
            db.execute('INSERT OR REPLACE INTO project_details VALUES(?,?,?,?,?,?)',(project['id'],description.strip(),instructions.strip(),version+1,1,now()))
        return self.get(project['id'])

    def assignments(self):
        with self.store.connect() as db:return dict(db.execute('SELECT chat_id,project_id FROM chat_projects').fetchall())

    def assign(self,chat_id,project_id,expected_project_id,title='새 대화'):
        with self.store.connect() as db:
            current=db.execute('SELECT project_id FROM chat_projects WHERE chat_id=?',(chat_id,)).fetchone()
            if (current[0] if current else None)!=expected_project_id:raise APIError('대화의 프로젝트가 변경됐습니다. 다시 불러오세요.',409)
        if project_id:project_id=self.get(project_id)['id']
        else:
            project_id=str(uuid5(NAMESPACE_URL,'gpt-local-chat:'+chat_id))
            try:home=self.get(project_id)
            except APIError as exc:
                if exc.status!=404:raise
                home=None
            with self.store.connect() as db:
                others=db.execute('SELECT 1 FROM chat_projects WHERE project_id=? AND chat_id!=?',(project_id,chat_id)).fetchone()
            if home and (home['listed'] or others):project_id=str(uuid4());home=None
            if not home:self.create(automatic_name(title),project_id=project_id,listed=False)
        with self.store.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            row=db.execute('SELECT project_id FROM chat_projects WHERE chat_id=?',(chat_id,)).fetchone()
            if (row[0] if row else None)!=expected_project_id:raise APIError('대화의 프로젝트가 변경됐습니다. 다시 불러오세요.',409)
            db.execute('INSERT OR REPLACE INTO chat_projects VALUES(?,?)',(chat_id,project_id))
        return self.get(project_id)

    def configure(self, project_id, body):
        project = self.get(project_id)
        project_id = project['id']
        changes = execution_changes(body)
        if 'sandbox_read_paths' in body:
            from .sandbox import read_paths
            paths = read_paths(body['sandbox_read_paths'], Path(project['root']).resolve(), self.private)
            changes['sandbox_read_paths'] = [str(path) for path in paths]
        if 'permission_rules' in body:
            changes['permission_rules'] = rules(body['permission_rules'])
        with self.store.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            row = db.execute('SELECT config FROM projects WHERE id=?', (project_id,)).fetchone()
            stored = json.loads(row['config'])
            if 'workers' in changes:
                changes['workers']=stored.get('workers',{}) | changes['workers']
            stored.update(changes)
            db.execute('UPDATE projects SET config=? WHERE id=?', (encode(stored), project_id))
        return self.get(project_id)
