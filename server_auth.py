"""Single-owner remote hosting authentication; local loopback remains unchanged."""
import base64
import hashlib
import hmac
from http.cookies import SimpleCookie,CookieError
import json
import os
from pathlib import Path
import secrets
import threading
import time
from provider import APIError
from secure_backends import private_write

PASSWORD_MINIMUM_ENV = 'GPT_LOCAL_MIN_PASSWORD_LENGTH'
DEFAULT_PASSWORD_MINIMUM = 12


def minimum_password_length():
    value = os.environ.get(PASSWORD_MINIMUM_ENV, str(DEFAULT_PASSWORD_MINIMUM))
    if value.isascii() and value.isdecimal() and len(value) <= 4:
        minimum = int(value)
        if 8 <= minimum <= 1024:
            return minimum
    raise APIError(f'{PASSWORD_MINIMUM_ENV} must be an integer from 8 to 1024.', 500)


class ServerAuth:
    def __init__(self,directory,required=False):
        self.path=Path(directory)/'auth.json';self.required=required;self.lock=threading.RLock();self.sessions={};self.failures=[]
        self.min_password_length = minimum_password_length()
        if required and not self.path.exists():raise APIError('원격 호스팅 전에 --set-password로 로그인 비밀번호를 설정하세요.',503)

    def _validate_password_length(self, password, label):
        if not isinstance(password, str) or not self.min_password_length <= len(password) <= 1024:
            raise APIError(f'{label}는 {self.min_password_length}~1024자로 입력하세요.')

    def set_password(self,password):
        self._validate_password_length(password, '로그인 비밀번호')
        salt=secrets.token_bytes(32);iterations=600000
        with self.lock:
            private_write(self.path,json.dumps(dict(version=1,salt=base64.b64encode(salt).decode(),
                iterations=iterations,hash=hashlib.pbkdf2_hmac('sha256',password.encode(),salt,iterations).hex())).encode())
            self.sessions.clear();self.failures.clear()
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
        with self.lock:
            self._verify(current)
            self.set_password(password)
    def login(self,password):
        if not self.required:raise APIError('로컬 모드에서는 로그인이 필요하지 않습니다.')
        with self.lock:
            stamp=self._verify(password)
            token=secrets.token_urlsafe(32);self.sessions[token]=(time.time()+7*86400,stamp)
            if len(self.sessions)>128:self.sessions.pop(next(iter(self.sessions)))
            return token
    def authorized(self,cookie):
        return not self.required or self.authenticated(cookie)

    def authenticated(self,cookie):
        try:
            parsed=SimpleCookie();parsed.load(cookie or '');token=parsed['gpt_local_session'].value
        except (CookieError,KeyError):return False
        with self.lock:
            session=self.sessions.get(token)
            if not session:return False
            try:current=hashlib.sha256(self.path.read_bytes()).hexdigest()
            except OSError:return False
            if session[0]<time.time() or not hmac.compare_digest(session[1],current):self.sessions.pop(token,None);return False
            return True
    def logout(self,cookie):
        try:
            parsed=SimpleCookie();parsed.load(cookie or '');token=parsed['gpt_local_session'].value
        except (CookieError,KeyError):return
        with self.lock:self.sessions.pop(token,None)
