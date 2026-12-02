"""Single-owner remote hosting authentication; local loopback remains unchanged."""
import base64
import hashlib
import hmac
from http.cookies import SimpleCookie,CookieError
import json
from pathlib import Path
import secrets
import threading
import time
from provider import APIError
from secure_backends import private_write

class ServerAuth:
    def __init__(self,directory,required=False):
        self.path=Path(directory)/'auth.json';self.required=required;self.lock=threading.RLock();self.sessions={};self.failures=[]
        if required and not self.path.exists():raise APIError('원격 호스팅 전에 --set-password로 로그인 비밀번호를 설정하세요.',503)
    def set_password(self,password):
        if not isinstance(password,str) or not 12<=len(password)<=1024:raise APIError('로그인 비밀번호는 12자 이상이어야 합니다.')
        salt=secrets.token_bytes(32);iterations=600000
        private_write(self.path,json.dumps(dict(version=1,salt=base64.b64encode(salt).decode(),
            iterations=iterations,hash=hashlib.pbkdf2_hmac('sha256',password.encode(),salt,iterations).hex())).encode())
        with self.lock:self.sessions.clear()
    def login(self,password):
        if not self.required:raise APIError('로컬 모드에서는 로그인이 필요하지 않습니다.')
        if not isinstance(password,str) or len(password)>1024:raise APIError('비밀번호를 확인하세요.',401)
        with self.lock:
            now=time.monotonic();self.failures=[t for t in self.failures if now-t<60]
            if len(self.failures)>=10:raise APIError('잠시 후 다시 로그인하세요.',429)
            config=json.loads(self.path.read_text(encoding='utf-8'))
            digest=hashlib.pbkdf2_hmac('sha256',password.encode(),base64.b64decode(config['salt']),config['iterations']).hex()
            if not hmac.compare_digest(digest,config['hash']):
                self.failures.append(now);raise APIError('비밀번호가 맞지 않습니다.',401)
            token=secrets.token_urlsafe(32);self.sessions[token]=time.time()+7*86400
            if len(self.sessions)>128:self.sessions.pop(next(iter(self.sessions)))
            return token
    def authorized(self,cookie):
        if not self.required:return True
        try:
            parsed=SimpleCookie();parsed.load(cookie or '');token=parsed['gpt_local_session'].value
        except (CookieError,KeyError):return False
        with self.lock:
            expires=self.sessions.get(token,0)
            if expires<time.time():self.sessions.pop(token,None);return False
            return True
    def logout(self,cookie):
        try:
            parsed=SimpleCookie();parsed.load(cookie or '');token=parsed['gpt_local_session'].value
        except (CookieError,KeyError):return
        with self.lock:self.sessions.pop(token,None)
