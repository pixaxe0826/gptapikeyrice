"""Single-owner remote hosting authentication; local loopback remains unchanged."""
import base64
from contextlib import contextmanager
import hashlib
import hmac
from http.cookies import CookieError, SimpleCookie
import json
import os
from pathlib import Path
import secrets
import sqlite3
import threading
import time
from uuid import uuid4
from provider import APIError
from secure_backends import private_write

PASSWORD_MINIMUM_ENV = 'GPT_LOCAL_MIN_PASSWORD_LENGTH'
DEFAULT_PASSWORD_MINIMUM = 12
SESSION_SECONDS = 7 * 86400
MAX_SESSIONS = 128


def minimum_password_length():
    value = os.environ.get(PASSWORD_MINIMUM_ENV, str(DEFAULT_PASSWORD_MINIMUM))
    if value.isascii() and value.isdecimal() and len(value) <= 4:
        minimum = int(value)
        if 8 <= minimum <= 1024:
            return minimum
    raise APIError(f'{PASSWORD_MINIMUM_ENV} must be an integer from 8 to 1024.', 500)


def device_label(user_agent):
    ua = (user_agent or '')[:512]
    browsers = (('Edg', 'Edge'), ('OPR', 'Opera'), ('Firefox', 'Firefox'),
                ('FxiOS', 'Firefox'), ('Chrome', 'Chrome'), ('CriOS', 'Chrome'), ('Safari', 'Safari'))
    platforms = (('Android', 'Android'), ('iPhone', 'iPhone'), ('iPad', 'iPad'),
                 ('Windows', 'Windows'), ('Macintosh', 'macOS'), ('Linux', 'Linux'))
    browser = next((label for marker, label in browsers if marker + '/' in ua), '알 수 없는 브라우저')
    platform = next((label for marker, label in platforms if marker in ua), '')
    return browser + (' · ' + platform if platform else '')


def cookie_hash(cookie):
    try:
        parsed = SimpleCookie()
        parsed.load(cookie or '')
        token = parsed['gpt_local_session'].value.encode('ascii')
    except (CookieError, KeyError, UnicodeError):
        return None
    return hashlib.sha256(token).hexdigest()


class ServerAuth:
    def __init__(self,directory,required=False):
        self.path = Path(directory) / 'auth.json'
        self.session_path = self.path.with_name('sessions.sqlite3')
        self.required = required
        self.lock = threading.RLock()
        self.failures = []
        self.min_password_length = minimum_password_length()
        if required and not self.path.exists():raise APIError('원격 호스팅 전에 --set-password로 로그인 비밀번호를 설정하세요.',503)

    @contextmanager
    def _session_db(self):
        self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        flags = os.O_CREAT | os.O_WRONLY | getattr(os, 'O_NOFOLLOW', 0)
        fd = os.open(self.session_path, flags, 0o600)
        try:
            if os.name != 'nt':
                os.fchmod(fd, 0o600)
        finally:
            os.close(fd)
        db = sqlite3.connect(self.session_path)
        db.row_factory = sqlite3.Row
        try:
            with db:
                db.execute('BEGIN IMMEDIATE')
                db.execute("""CREATE TABLE IF NOT EXISTS sessions (
                    token_hash TEXT PRIMARY KEY, id TEXT UNIQUE NOT NULL, auth_stamp TEXT NOT NULL,
                    device TEXT NOT NULL, created_at INTEGER NOT NULL, expires_at INTEGER NOT NULL,
                    last_seen INTEGER NOT NULL)""")
                yield db
        except sqlite3.Error:
            raise APIError('로그인 세션 저장소를 열거나 저장하지 못했습니다.', 500) from None
        finally:
            db.close()

    def _prune(self, db, stamp, now):
        db.execute('DELETE FROM sessions WHERE expires_at <= ? OR auth_stamp != ?', (now, stamp))

    def _current_session(self, db, token_hash):
        now = int(time.time())
        try:
            stamp = hashlib.sha256(self.path.read_bytes()).hexdigest()
        except FileNotFoundError:
            return None
        self._prune(db, stamp, now)
        session = db.execute('SELECT * FROM sessions WHERE token_hash=?', (token_hash,)).fetchone()
        if session and now - session['last_seen'] >= 60:
            db.execute('UPDATE sessions SET last_seen=? WHERE token_hash=?', (now, token_hash))
        return session

    def _validate_password_length(self, password, label):
        if not isinstance(password, str) or not self.min_password_length <= len(password) <= 1024:
            raise APIError(f'{label}는 {self.min_password_length}~1024자로 입력하세요.')

    def set_password(self,password):
        self._validate_password_length(password, '로그인 비밀번호')
        salt=secrets.token_bytes(32);iterations=600000
        with self.lock:
            with self._session_db() as db:
                self._save_password(db, password, salt, iterations)

    def _save_password(self, db, password, salt, iterations):
        private_write(self.path,json.dumps(dict(version=1,salt=base64.b64encode(salt).decode(),
                iterations=iterations,hash=hashlib.pbkdf2_hmac('sha256',password.encode(),salt,iterations).hex())).encode())
        db.execute('DELETE FROM sessions')
        self.failures.clear()
    def _verify(self,password):
        if not isinstance(password,str) or len(password)>1024:raise APIError('비밀번호를 확인하세요.',401)
        now=time.monotonic();self.failures=[t for t in self.failures if now-t<60]
        if len(self.failures)>=10:raise APIError('잠시 후 다시 시도하세요.',429)
        raw=self.path.read_bytes();config=json.loads(raw)
        digest=hashlib.pbkdf2_hmac('sha256',password.encode(),base64.b64decode(config['salt']),config['iterations']).hex()
        if not hmac.compare_digest(digest,config['hash']):
            self.failures.append(now);raise APIError('비밀번호가 맞지 않습니다.',401)
        return hashlib.sha256(raw).hexdigest()
    def change_password(self,current,password,confirmation):
        if not self.required:raise APIError('서버 로그인 모드에서만 비밀번호를 변경할 수 있습니다.')
        self._validate_password_length(password, '새 비밀번호')
        if password!=confirmation:raise APIError('새 비밀번호가 일치하지 않습니다.')
        with self.lock, self._session_db() as db:
            self._verify(current)
            self._save_password(db, password, secrets.token_bytes(32), 600000)

    def login(self, password, user_agent=''):
        if not self.required:
            raise APIError('로컬 모드에서는 로그인이 필요하지 않습니다.')
        with self.lock, self._session_db() as db:
            stamp = self._verify(password)
            token = secrets.token_urlsafe(32)
            now = int(time.time())
            self._prune(db, stamp, now)
            db.execute('INSERT INTO sessions VALUES (?, ?, ?, ?, ?, ?, ?)',
                       (hashlib.sha256(token.encode()).hexdigest(), uuid4().hex, stamp,
                        device_label(user_agent), now, now + SESSION_SECONDS, now))
            db.execute('DELETE FROM sessions WHERE rowid IN (SELECT rowid FROM sessions '
                       'ORDER BY created_at DESC, rowid DESC LIMIT -1 OFFSET ?)', (MAX_SESSIONS,))
        return token

    def authorized(self, cookie):
        return not self.required or self.authenticated(cookie)

    def authenticated(self, cookie):
        token_hash = cookie_hash(cookie)
        if not token_hash or not self.required:
            return False
        with self._session_db() as db:
            return self._current_session(db, token_hash) is not None

    def logout(self, cookie):
        token_hash = cookie_hash(cookie)
        if token_hash and self.required:
            with self._session_db() as db:
                db.execute('DELETE FROM sessions WHERE token_hash=?', (token_hash,))

    def sessions(self, cookie):
        if not self.required:
            return []
        with self._session_db() as db:
            current = self._current_session(db, cookie_hash(cookie))
            if current is None:
                raise APIError('로그인이 필요합니다.', 401)
            rows = db.execute('SELECT id, device, created_at, last_seen, expires_at, id=? AS current '
                              'FROM sessions ORDER BY current DESC, last_seen DESC', (current['id'],))
            return [dict(row, current=bool(row['current'])) for row in rows]

    def revoke(self, cookie, session_id=None, *, others=False):
        if not self.required:
            raise APIError('서버 로그인 모드에서만 세션을 종료할 수 있습니다.')
        with self._session_db() as db:
            current = self._current_session(db, cookie_hash(cookie))
            if current is None:
                raise APIError('로그인이 필요합니다.', 401)
            if others:
                db.execute('DELETE FROM sessions WHERE id!=?', (current['id'],))
                return False
            if not isinstance(session_id, str) or len(session_id) != 32:
                raise APIError('종료할 세션을 선택하세요.')
            db.execute('DELETE FROM sessions WHERE id=?', (session_id,))
            return session_id == current['id']
