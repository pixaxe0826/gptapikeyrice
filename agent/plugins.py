"""Install trusted local plugin manifests and resolve project-scoped features."""
import json
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import threading
from urllib.parse import urlsplit

from provider import APIError
from .files import redact
from .mcp import read_toml
from .processes import environment
from .store import encode

SLUG = re.compile(r'[a-z][a-z0-9_-]{0,39}\Z')
FEATURES = frozenset(('mcp', 'skills', 'commands', 'hooks'))


def document(path, limit=64000):
    if path.is_symlink() or not path.is_file():
        raise APIError('플러그인에 일반 파일이 필요합니다.')
    with path.open('rb') as stream:
        data = stream.read(limit + 1)
    if len(data) > limit:
        raise APIError('플러그인 파일 크기 한도를 확인하세요.')
    try:
        return data.decode('utf-8-sig')
    except UnicodeError:
        raise APIError('플러그인 파일은 UTF-8이어야 합니다.') from None


def read_json(path):
    try:
        return json.loads(document(path))
    except ValueError:
        raise APIError('플러그인 JSON을 읽지 못했습니다.') from None


def skill_info(path):
    text = document(path)
    match = re.match(r'^---\s*\n(.*?)\n---\s*\n', text, re.S)
    header = match.group(1) if match else ''
    desc = re.search('(?m)^description:\\s*(.+)$', header)
    name = re.search('(?m)^name:\\s*(.+)$', header)
    return {'name': redact(name.group(1).strip(' "\'') if name else path.stem)[:100],
            'description': redact(desc.group(1).strip(' "\'') if desc else '')[:400]}


class Plugins:
    def __init__(self, router, data):
        self.router = router
        self.store = router.store
        self.directory = Path(data) / 'plugins'
        self.lock = threading.RLock()
        with self.store.connect() as db:
            db.execute('''CREATE TABLE IF NOT EXISTS plugins(
                scope TEXT, name TEXT, metadata TEXT, enabled INTEGER, PRIMARY KEY(scope,name))''')

    @staticmethod
    def mcp_scope(scope, name):
        return 'plugin:' + (scope or 'global') + ':' + name

    def rows(self, scope):
        with self.store.connect() as db:
            return {row['name']: dict(json.loads(row['metadata']), scope=scope, enabled=bool(row['enabled'])) for row in
                    db.execute('SELECT * FROM plugins WHERE scope=? ORDER BY name', (scope,))}

    def effective(self, project):
        parent=self.router.projects.get(project)['config'].get('parent_project_id') if project else None
        inherited=self.rows(parent) if parent else {}
        return [item for item in (self.rows('') | inherited | self.rows(project)).values() if item['enabled']]

    def folder(self, scope, name):
        return self.directory / (scope or 'global') / name

    def install(self, scope, source, source_type):
        if not isinstance(source, str) or not source or len(source) > 4096:
            raise APIError('플러그인 위치를 확인하세요.')
        self.directory.mkdir(parents=True, exist_ok=True)
        if source_type == 'folder':
            root = Path(source).expanduser().resolve()
            if root.is_relative_to(self.router.projects.private) or self.router.projects.private.is_relative_to(root):
                raise APIError('앱 데이터 폴더에서 플러그인을 설치할 수 없습니다.',403)
            return self.copy(scope, root)
        parsed = urlsplit(source)
        if (source_type != 'git' or parsed.scheme not in ('https', 'ssh') or not parsed.hostname
                or parsed.password or (parsed.scheme == 'https' and parsed.username)
                or parsed.query or parsed.fragment or redact(source) != source):
            raise APIError('인증 정보 없는 HTTPS 또는 SSH Git 주소를 입력하세요.')
        if scope and not self.router.projects.get(scope)['config']['internet']:
            raise APIError('프로젝트 인터넷 연결이 꺼져 있습니다.',403)
        with tempfile.TemporaryDirectory(dir=self.directory) as temp:
            root = Path(temp) / 'checkout'
            try:
                result = subprocess.run(['git','clone','--depth','1','--no-recurse-submodules','--',source,str(root)],
                                        env=environment(), stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=120)
            except (OSError, subprocess.TimeoutExpired):
                raise APIError('플러그인 Git 저장소에 연결하지 못했습니다.',502) from None
            if result.returncode:
                raise APIError('플러그인 Git 저장소를 복제하지 못했습니다.',502)
            return self.copy(scope, root)

    def copy(self, scope, source):
        manifest = read_json(source / 'plugin.json')
        if not isinstance(manifest, dict):
            raise APIError('plugin.json 형식을 확인하세요.')
        name, version, permissions = (manifest.get(key) for key in ('name', 'version', 'permissions'))
        if (not isinstance(name, str) or not SLUG.fullmatch(name) or not isinstance(version, str)
                or not 1 <= len(version) <= 80 or not isinstance(permissions, list)
                or any(not isinstance(value,str) or value not in FEATURES for value in permissions)):
            raise APIError('plugin.json의 name, version, permissions를 확인하세요.')
        metadata = {'name': name, 'version': redact(version), 'permissions': sorted(set(permissions))}
        target = self.folder(scope, name)
        mcp_scope = self.mcp_scope(scope, name)
        with self.lock:
            if target.exists() or name in self.rows(scope):
                raise APIError('같은 이름의 플러그인이 이미 설치되어 있습니다.',409)
            target.parent.mkdir(parents=True, exist_ok=True)
            servers = {}
            metadata['skills'], metadata['commands'] = [], []
            with tempfile.TemporaryDirectory(dir=target.parent) as stage:
                staged = Path(stage) / name
                staged.mkdir()
                (staged/'plugin.json').write_text(encode(metadata),encoding='utf-8')
                for feature in ('skills','commands'):
                    directory = source / feature
                    if feature not in permissions or not directory.is_dir() or directory.is_symlink():
                        continue
                    (staged/feature).mkdir()
                    for path in sorted(directory.glob('*.md'))[:60]:
                        if not SLUG.fullmatch(path.stem) or path.is_symlink():
                            continue
                        text = document(path)
                        saved = staged / feature / path.name
                        saved.write_text(redact(text),encoding='utf-8')
                        entry = {'id': name + '/' + path.stem, 'file': path.name}
                        metadata[feature].append(dict(entry,**skill_info(saved)))
                if 'mcp' in permissions and (source/'mcp.toml').exists():
                    servers = read_toml(document(source/'mcp.toml')).get('mcp_servers',{})
                    if not isinstance(servers,dict) or len(servers)>20:
                        raise APIError('플러그인 MCP 서버 목록을 확인하세요.')
                if 'hooks' in permissions and (source/'hooks.json').exists():
                    from .hooks import validate_hooks
                    metadata['hooks'] = validate_hooks(read_json(source/'hooks.json'))
                    (staged/'hooks.json').write_text(encode(metadata['hooks']),encoding='utf-8')
                try:
                    for server_name, raw in servers.items():
                        self.router.mcp.put(mcp_scope,server_name,raw,allow_trust=False)
                    staged.rename(target)
                    with self.store.connect() as db:
                        db.execute('INSERT INTO plugins VALUES(?,?,?,0)',(scope,name,encode(metadata)))
                except Exception:
                    for server_name in self.router.mcp.configuration(mcp_scope):
                        self.router.mcp.remove(mcp_scope,server_name)
                    if target.exists():shutil.rmtree(target)
                    raise
        return metadata

    def set_enabled(self, scope, name, enabled):
        with self.lock, self.store.connect() as db:
            if type(enabled) is not bool or not db.execute('UPDATE plugins SET enabled=? WHERE scope=? AND name=?',
                                                          (int(enabled),scope,name)).rowcount:
                raise APIError('플러그인이 없습니다.',404)
        self.router.mcp.close_plugins(name, scope)

    def remove(self, scope, name):
        with self.lock:
            self.set_enabled(scope,name,False)
            mcp_scope = self.mcp_scope(scope,name)
            for server in self.router.mcp.configuration(mcp_scope):
                self.router.mcp.remove(mcp_scope,server)
            target=self.folder(scope,name)
            if target.exists():shutil.rmtree(target)
            with self.store.connect() as db:
                db.execute('DELETE FROM plugins WHERE scope=? AND name=?',(scope,name))

    def mcp_servers(self, project):
        result = {}
        for plugin in self.effective(project):
            for name,row in self.router.mcp.configuration(self.mcp_scope(plugin['scope'],plugin['name'])).items():
                result['plugin-'+plugin['name']+'__'+name] = row
        return result

    def find(self, project, feature, identifier):
        for plugin in self.effective(project):
            for entry in plugin.get(feature,[]):
                if entry['id']==identifier:
                    return self.folder(plugin['scope'],plugin['name']) / feature / entry['file']
        return None

    def skill(self, project, identifier):
        path = self.find(project,'skills',identifier)
        if path is None:
            raise APIError('이 프로젝트에서 활성화된 스킬을 선택하세요.',404)
        return {'skill': identifier, 'body': redact(document(path))}

    def expand(self, project, prompt):
        parts=prompt.split(maxsplit=1)
        command=parts[0] if parts else ''
        arguments=parts[1] if len(parts)>1 else ''
        if not command.startswith('/'):
            return prompt
        target = self.find(project,'commands',command[1:])
        if target is None:
            return prompt
        template = redact(document(target))
        if '{{arguments}}' in template:
            expanded=template.replace('{{arguments}}',arguments,1)
            if len(expanded)>200000:raise APIError('명령 템플릿을 적용한 요청이 너무 큽니다.',413)
            return expanded
        return template + ('\n\n' + arguments if arguments else '')

    def command_catalog(self, project):
        commands = []
        for plugin in self.effective(project):
            for item in plugin.get('commands', []):
                description = item.get('description')
                if description is None:  # Older installs kept only the ID and filename.
                    file = self.folder(plugin['scope'],plugin['name'])/'commands'/item['file']
                    try:
                        description = skill_info(file)['description']
                    except (APIError, OSError):
                        continue
                name = '/' + item['id']
                commands.append({'id':name, 'label':name, 'description':description or '플러그인 명령 · '+plugin['name'],
                                 'insert':name+' '})
        return commands

    def catalog(self, project):
        return [{key:item[key] for key in ('id','name','description')}
                for plugin in self.effective(project) for item in plugin.get('skills',[])]
