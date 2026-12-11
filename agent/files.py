"""Version-checked project file tools and human-readable change receipts."""
import difflib
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import tempfile
import threading
from uuid import uuid4

from provider import APIError
from .store import now

MAX_FILE=4_000_000
SKIP={'.git','node_modules','.runtime','__pycache__','.venv','venv'}


def digest(data): return hashlib.sha256(data).hexdigest()

def version(path):
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None
    if not stat.S_ISREG(info.st_mode):
        raise APIError('일반 파일만 변경할 수 있습니다.', 409)
    return [info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns, info.st_mode]


def stage_file(target, data, mode=None):
    temp = None
    try:
        with tempfile.NamedTemporaryFile(dir=target.parent, delete=False) as stream:
            temp = Path(stream.name)
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        if mode is not None:
            temp.chmod(stat.S_IMODE(mode))
        return temp
    except BaseException:
        if temp is not None:
            temp.unlink(missing_ok=True)
        raise

SECRET_SUFFIXES=('.dpapi','.pem','.key','.p12','.pfx')
SECRET_FILENAMES=('.env','id_rsa','id_ed25519','credentials.json','auth.json',
                  '.git-credentials','.netrc','.npmrc','.pypirc')


def secret_name(path):
    name=Path(path).name.lower()
    return name in SECRET_FILENAMES or name.startswith('.env.') or name.endswith(SECRET_SUFFIXES)


_secrets = frozenset()
_secrets_lock = threading.Lock()


def register_secret(value):
    global _secrets
    if not isinstance(value, str) or not value:
        return
    variants = {value, json.dumps(value, ensure_ascii=False)[1:-1], json.dumps(value, ensure_ascii=True)[1:-1]}
    with _secrets_lock:
        _secrets = _secrets | variants


def redact(text):
    for value in sorted(_secrets, key=len, reverse=True):
        text=text.replace(value,'[REDACTED]')
    text=re.sub(r'\b(?:gh[pousr]_[A-Za-z0-9_]{20,}|github_pat_[A-Za-z0-9_]{20,})','[REDACTED_GIT_TOKEN]',text)
    text=re.sub(r'(https?://)[^\s/@]+@',r'\1[REDACTED]@',text)
    text=re.sub(r'\bsk-(?:proj-|svcacct-)?[A-Za-z0-9_-]{18,}', '[REDACTED_API_KEY]',text)
    text=re.sub(r'(?im)((?:api[_-]?key|access[_-]?token|secret[_-]?key)\s*[=:]\s*[\"\']?)[^\s\"\',;]{12,}',r'\1[REDACTED]',text)
    return text


class Files:
    def __init__(self, store, projects):
        self.store=store;self.projects=projects
        self.locks={};self.lock=threading.RLock()
        with store.connect() as db:
            db.execute('''CREATE TABLE IF NOT EXISTS file_changes(
                id TEXT PRIMARY KEY,run_id TEXT,project_id TEXT,path TEXT,
                before_hash TEXT,after_hash TEXT,before_text TEXT,after_text TEXT,created_at TEXT)''')
            db.execute('''CREATE TABLE IF NOT EXISTS checkpoint_changes(
                change_id TEXT PRIMARY KEY, before_version TEXT, after_version TEXT NOT NULL, before_bytes BLOB)''')

    def path(self, project_id, value, directory=False):
        if not isinstance(value,str) or not value or len(value)>4096 or '\0' in value:
            raise APIError('파일 경로를 확인하세요.')
        if value.startswith(('\\\\?\\','\\\\.\\')): raise APIError('장치 경로는 사용할 수 없습니다.')
        root=Path(self.projects.get(project_id)['root']).resolve()
        raw=Path(value)
        if any(':' in part for part in raw.parts[1:] if part not in ('/','\\')) or (not raw.is_absolute() and ':' in value):
            raise APIError('파일 스트림 경로는 사용할 수 없습니다.')
        relative=raw.relative_to(root) if raw.is_absolute() and raw.is_relative_to(root) else raw
        if any(part.lower()=='.git' or secret_name(part) for part in relative.parts):
            raise APIError('인증·비밀 파일은 파일 도구로 읽거나 변경할 수 없습니다.',403)
        candidate=(raw if raw.is_absolute() else root/raw).resolve()
        if not candidate.is_relative_to(root): raise APIError('작업 폴더 밖의 파일입니다.',403)
        if not directory and candidate==root: raise APIError('파일 경로가 필요합니다.')
        if os.name=='nt' and candidate.is_reserved(): raise APIError('Windows 예약 파일 이름입니다.')
        # Also check the resolved path (a symlink may point at a secret within the root).
        if any(part.lower()=='.git' or secret_name(part) for part in candidate.relative_to(root).parts):
            raise APIError('인증·비밀 파일은 사용할 수 없습니다.',403)
        return candidate

    def file_lock(self, path):
        key=os.path.normcase(str(path))
        with self.lock: return self.locks.setdefault(key,threading.RLock())

    def listing(self, project_id, path='.', limit=1000, cursor=None):
        base=self.path(project_id,path,True);root=Path(self.projects.get(project_id)['root']).resolve()
        if not base.is_dir(): raise APIError('폴더를 찾을 수 없습니다.',404)
        try:offset=int(cursor) if cursor is not None else 0
        except (ValueError,TypeError):raise APIError('파일 목록 커서를 확인하세요.') from None
        if not 0<=offset<=100000 or type(limit) is not int or not 1<=limit<=2000:raise APIError('파일 목록 범위를 확인하세요.')
        entries=[];seen=0;depth_limited=False
        def walk(folder,depth):
            nonlocal seen,depth_limited
            if depth>64:depth_limited=True;return
            if len(entries)>limit:return
            try: children=sorted(folder.iterdir(),key=lambda p:(not p.is_dir(),p.name.casefold()))
            except OSError:raise APIError('폴더 읽기 권한을 확인하세요: '+folder.relative_to(root).as_posix(),403) from None
            for entry in children:
                if len(entries)>limit:return
                if entry.name.lower() in SKIP or secret_name(entry.name) or entry.is_symlink():continue
                resolved=entry.resolve()
                if not resolved.is_relative_to(root):continue
                kind='directory' if entry.is_dir() else 'file'
                if seen>=offset:entries.append({'path':entry.relative_to(root).as_posix(),'type':kind,
                                'size':entry.stat().st_size if kind=='file' else 0})
                seen+=1
                if kind=='directory':walk(entry,depth+1)
        walk(base,0)
        more=len(entries)>limit
        return {'files':entries[:limit],'truncated':more or depth_limited,'depth_limited':depth_limited,'next_cursor':str(offset+limit) if more and offset+limit<=100000 else None}

    def read(self, project_id, path, offset=1, limit=300):
        target=self.path(project_id,path)
        if not target.is_file(): raise APIError('파일을 찾을 수 없습니다.',404)
        if target.stat().st_size>MAX_FILE:raise APIError('텍스트 읽기 한도는 4 MB입니다.',413)
        if type(offset) is not int or type(limit) is not int or offset<1 or not 1<=limit<=2000:
            raise APIError('읽을 줄 범위를 확인하세요.')
        data=target.read_bytes()
        if len(data)>MAX_FILE:raise APIError('파일이 큽니다. 다운로드하거나 검색 범위를 줄이세요.',413)
        if b'\0' in data:raise APIError('바이너리 파일은 텍스트로 읽을 수 없습니다.')
        try:text=data.decode('utf-8-sig').replace('\r\n','\n')
        except UnicodeDecodeError:raise APIError('UTF-8 텍스트 파일이 아닙니다.') from None
        lines=text.splitlines(keepends=True)
        chunk=''.join(lines[offset-1:offset-1+limit]);truncated=len(chunk)>32000
        visible=chunk[:32000]
        completed_lines=len(visible.splitlines(keepends=True))
        if truncated and visible and not visible.endswith('\n'):completed_lines=max(0,completed_lines-1)
        safe_text=redact(visible)
        return {'path':str(target.relative_to(Path(self.projects.get(project_id)['root']))).replace('\\','/'),
                'content':safe_text,'redacted':safe_text!=visible,'end_line':offset-1+completed_lines,
                'content_hash':digest(data),'total_lines':len(lines),
                'offset':offset,'truncated':truncated or offset-1+limit<len(lines),'bytes':len(data)}

    def write(self, project_id, path, content, expected_hash=None, run_id=None, binary=None):
        target=self.path(project_id,path)
        if binary is None and not isinstance(content,str):raise APIError('파일 내용을 확인하세요.')
        if expected_hash is not None and (not isinstance(expected_hash,str) or not re.fullmatch('[a-f0-9]{64}',expected_hash)):
            raise APIError('기준 파일 해시를 확인하세요.')
        with self.file_lock(target):
            before_version = version(target)
            if target.is_file() and target.stat().st_size>MAX_FILE:raise APIError('파일 쓰기 한도는 4 MB입니다.',413)
            before=target.read_bytes() if target.exists() and target.is_file() else None
            if target.exists() and not target.is_file():raise APIError('폴더를 덮어쓸 수 없습니다.')
            actual=digest(before) if before is not None else None
            if actual!=expected_hash:raise APIError('파일이 변경됐습니다. 최신 내용을 읽고 다시 수정하세요.',409)
            if binary is not None:data=binary
            else:
                text=content.replace('\r\n','\n')
                if before and b'\r\n' in before:text=text.replace('\n','\r\n')
                data=text.encode('utf-8-sig' if before and before.startswith(b'\xef\xbb\xbf') else 'utf-8')
            if len(data)>MAX_FILE:raise APIError('파일 쓰기 한도는 4 MB입니다.',413)
            target.parent.mkdir(parents=True,exist_ok=True)
            self.path(project_id,path)  # Re-resolve after creating parents.
            temp=None
            try:
                temp = stage_file(target, data, before_version[-1] if before_version else None)
                if version(target) != before_version or (digest(target.read_bytes()) if target.is_file() else None)!=actual:
                    raise APIError('쓰기 전에 파일이 변경됐습니다. 다시 읽으세요.',409)
                os.replace(temp,target)
                after_version = version(target)
            finally:
                if temp and temp.exists():temp.unlink()
            before_text=self._text(before or b'');after_text=self._text(data)
            rel=target.relative_to(Path(self.projects.get(project_id)['root'])).as_posix()
            with self.store.connect() as db:
                change_id=self.record_change(db,project_id,rel,run_id,before,data,before_version,after_version)
            diff=''.join(difflib.unified_diff(before_text.splitlines(True),after_text.splitlines(True),fromfile='a/'+rel,tofile='b/'+rel))
            return {'path':rel,'content_hash':digest(data),'bytes':len(data),'change_id':change_id,'diff':redact(diff[:24000]),'truncated':len(diff)>24000}

    def record_change(self, db, project_id, path, run_id, before, after, before_version, after_version):
        change_id=str(uuid4())
        db.execute('INSERT INTO file_changes VALUES(?,?,?,?,?,?,?,?,?)',
                   (change_id,run_id,project_id,path,digest(before) if before is not None else None,
                    digest(after),self._text(before or b''),self._text(after),now()))
        if run_id and not run_id.startswith('manual:'):
            db.execute('INSERT INTO checkpoint_changes VALUES(?,?,?,?)',
                       (change_id,json.dumps(before_version),json.dumps(after_version),before))
        return change_id

    @staticmethod
    def _text(data):
        try:return data.decode('utf-8-sig')[:500000] if b'\0' not in data else '[binary]'
        except UnicodeDecodeError:return '[binary]'

    def patch(self, project_id, path, edits, expected_hash, run_id=None):
        if not isinstance(edits,list) or not 1<=len(edits)<=100:raise APIError('수정 목록을 확인하세요.')
        target=self.path(project_id,path)
        with self.file_lock(target):
            data=target.read_bytes()
            if digest(data)!=expected_hash:raise APIError('파일이 변경됐습니다. 다시 읽으세요.',409)
            try:content=data.decode('utf-8-sig').replace('\r\n','\n')
            except UnicodeDecodeError:raise APIError('텍스트 파일이 아닙니다.') from None
            for edit in edits:
                if not isinstance(edit,dict) or not all(isinstance(edit.get(k),str) for k in ('old_text','new_text')) or not edit['old_text']:
                    raise APIError('수정 전·후 문장을 확인하세요.')
                old=edit['old_text'].replace('\r\n','\n')
                if content.count(old)!=1:raise APIError('수정할 문장이 없거나 여러 번 나옵니다. 고유한 주변 문맥을 포함하세요.',409)
                content=content.replace(old,edit['new_text'].replace('\r\n','\n'),1)
            return self.write(project_id,path,content,expected_hash,run_id)

    def changes(self, project_id, run_id=None):
        self.projects.get(project_id)
        with self.store.connect() as db:
            rows=db.execute('SELECT f.id,f.run_id,f.path,f.before_hash,f.after_hash,f.created_at,r.chat_id FROM file_changes f LEFT JOIN runs r ON r.id=f.run_id WHERE f.project_id=?'+(' AND f.run_id=?' if run_id else '')+' ORDER BY f.created_at DESC LIMIT 100',
                            (project_id,run_id) if run_id else (project_id,)).fetchall()
        return [dict(row) for row in rows]

    def diff(self, change_id):
        with self.store.connect() as db:row=db.execute('SELECT * FROM file_changes WHERE id=?',(change_id,)).fetchone()
        if not row:raise APIError('변경 기록이 없습니다.',404)
        value=dict(row)
        value['diff']=redact(''.join(difflib.unified_diff(value.pop('before_text').splitlines(True),value.pop('after_text').splitlines(True),fromfile='a/'+value['path'],tofile='b/'+value['path'])))
        return value
