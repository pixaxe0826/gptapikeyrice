"""Local-only ChatGPT chat. Python 3.10+, Windows, no pip dependencies."""
from __future__ import annotations

import argparse
import ctypes
from ctypes import wintypes
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import mimetypes
import os
import sys
from pathlib import Path
import socket
import sqlite3
import tempfile
import threading
from urllib.parse import parse_qs, urlsplit
import webbrowser
from uuid import uuid4
from knowledge import KnowledgeVault, GenerationRecord, VaultError, add_references, identifier
from config import DEFAULT_MODEL, Settings, validate_model, validate_effort, reasoning_profile, provider_for
from account import AccountService, UsageLedger
from provider import API_URL, APIError as AppError, openai_request, response_events
from agent.runner import RunManager
from agent.notifications import Notifications
from agent.anthropic import ClaudeModels, profile as claude_profile
from agent.local_provider import LocalAIModels
from agent import api as agent_api
from agent.tools import ToolRouter
from agent.processes import WindowsJob
from types import SimpleNamespace
from runtime_paths import resource_root,default_data_dir
from server_auth import SESSION_SECONDS, ServerAuth
from http_runtime import LocalHTTPServer

MODEL = DEFAULT_MODEL
ROOT = resource_root()
MAX_BODY = 12_000_000
MAX_TEXT = 1_000_000
APP_ID = "openai-local-chat-v1"
SHELL_PAGES = {"/": "index.html", "/login": "login.html"}


class DataBlob(ctypes.Structure):
    _fields_ = [("cbData", wintypes.DWORD),
                ("pbData", ctypes.POINTER(ctypes.c_ubyte))]


def dpapi(data: bytes, *, decrypt: bool = False) -> bytes:
    """Use current-user DPAPI. Never fall back to plaintext or machine scope."""
    if os.name != "nt":
        raise AppError("API 키 암호화 저장은 Windows에서 지원합니다.", 503)
    crypt32 = ctypes.WinDLL("crypt32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    protect = crypt32.CryptProtectData
    protect.argtypes = [ctypes.POINTER(DataBlob), wintypes.LPCWSTR,
                        ctypes.POINTER(DataBlob), ctypes.c_void_p,
                        ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(DataBlob)]
    protect.restype = wintypes.BOOL
    unprotect = crypt32.CryptUnprotectData
    unprotect.argtypes = [ctypes.POINTER(DataBlob), ctypes.c_void_p,
                          ctypes.POINTER(DataBlob), ctypes.c_void_p,
                          ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(DataBlob)]
    unprotect.restype = wintypes.BOOL
    kernel32.LocalFree.argtypes = [ctypes.c_void_p]
    kernel32.LocalFree.restype = ctypes.c_void_p
    buffer = (ctypes.c_ubyte * len(data)).from_buffer_copy(data)
    source = DataBlob(len(data), buffer)
    target = DataBlob()
    ok = (unprotect(ctypes.byref(source), None, None, None, None, 1,
                    ctypes.byref(target)) if decrypt else
          protect(ctypes.byref(source), "GPT Local / OpenAI", None,
                  None, None, 1, ctypes.byref(target)))
    if not ok:
        raise AppError("Windows 키 저장소를 열지 못했습니다. 같은 Windows 계정인지 확인하거나 키를 다시 저장하세요.", 503)
    try:
        return ctypes.string_at(target.pbData, target.cbData)
    finally:
        kernel32.LocalFree(ctypes.cast(target.pbData, ctypes.c_void_p))


def validate_key(value: object) -> str:
    if not isinstance(value, str):
        raise AppError("OpenAI API 키를 입력하세요.")
    value = value.strip()
    if not 8 <= len(value) <= 512 or any(not 33 <= ord(c) <= 126 for c in value):
        raise AppError("API 키 형식을 확인하세요. 공백·줄바꿈 없이 입력해야 합니다.")
    return value


def validate_blob(value):
    if not isinstance(value, str) or not 1 <= len(value) <= 250000 or '\0' in value:
        raise AppError('저장할 비밀 데이터의 형식이 올바르지 않습니다.')
    return value


class SecretStore:
    def __init__(self, directory: Path, filename="openai-key.dpapi",keychain_path=None,validator=validate_key):
        self.validate = validator
        self.path = directory / filename
        self.lock = threading.RLock()
        self.backend=None
        if sys.platform=='darwin':
            from secure_backends import MacKeychain
            self.backend=MacKeychain(directory,filename,keychain_path)
        elif sys.platform.startswith('linux'):
            from secure_backends import LinuxEncryptedStore
            self.backend=LinuxEncryptedStore(directory,filename)
        if self.backend:self.path=self.backend.path

    def load(self) -> str:
        with self.lock:
            if self.backend:return self.validate(self.backend.load())
            if not self.path.exists():
                raise AppError("먼저 설정에서 OpenAI API 키를 저장하세요.", 401)
            try:
                return self.validate(dpapi(self.path.read_bytes(), decrypt=True).decode("utf-8"))
            except (OSError, UnicodeError):
                raise AppError("저장된 키를 읽지 못했습니다. 설정에서 키를 다시 저장하세요.", 503) from None

    def save(self, value: object):
        key = self.validate(value)
        if self.backend:
            with self.lock:self.backend.save(key)
            return
        encrypted = dpapi(key.encode("utf-8"))
        with self.lock:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            temporary = None
            try:
                with tempfile.NamedTemporaryFile(dir=self.path.parent, delete=False) as stream:
                    temporary = Path(stream.name)
                    stream.write(encrypted)
                    stream.flush()
                    os.fsync(stream.fileno())
                os.replace(temporary, self.path)
            finally:
                if temporary and temporary.exists():
                    temporary.unlink()

    def delete(self):
        with self.lock:
            if self.backend:self.backend.delete();return
            self.path.unlink(missing_ok=True)


def validate_messages(value: object) -> list[dict]:
    if not isinstance(value, list) or not 1 <= len(value) <= 400:
        raise AppError("대화는 1~400개 메시지까지 보낼 수 있습니다. 새 대화를 시작하세요.")
    messages, size = [], 0
    for item in value:
        if (not isinstance(item, dict) or item.get("role") not in ("user", "assistant")
                or not isinstance(item.get("content"), str) or not item["content"].strip()):
            raise AppError("메시지 형식이 올바르지 않습니다.")
        size += len(item["content"])
        messages.append({"role": item["role"], "content": item["content"]})
    if size > MAX_TEXT:
        raise AppError("대화가 너무 깁니다. 필요한 내용을 나누어 새 대화로 보내세요.", 413)
    if messages[-1]["role"] != "user":
        raise AppError("마지막 메시지는 질문이어야 합니다.")
    return messages


class ChatServer(LocalHTTPServer):
    daemon_threads = True
    allow_reuse_address = os.name != 'nt'

    def server_bind(self):
        if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
            self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        super().server_bind()

    def __init__(self, port: int, directory: Path,host="127.0.0.1",public_origin=None,auth_required=None):
        from urllib.parse import urlsplit
        remote=host not in ('127.0.0.1','localhost')
        if remote and not public_origin:raise AppError('외부 수신에는 --public-origin과 --set-password가 필요합니다.',400)
        if public_origin:
            p=urlsplit(public_origin)
            if p.scheme not in ('http','https') or not p.hostname or p.username or p.password or p.path not in ('','/') or p.query or p.fragment:
                raise AppError('공개 접속 URL을 확인하세요.')
            if p.scheme!='https' and p.hostname not in ('127.0.0.1','localhost'):raise AppError('외부 URL에는 HTTPS 리버스 프록시를 사용하세요.')
            public_origin=public_origin.rstrip('/')
            remote=remote or p.hostname not in ('127.0.0.1','localhost')
        if remote and auth_required is False:raise AppError('외부 수신에서 로그인을 끌 수 없습니다.')
        self.auth=ServerAuth(directory,remote if auth_required is None else auth_required)
        super().__init__((host, port), Handler)
        self.secret_backend = lambda filename: SecretStore(directory,filename,validator=validate_blob)
        self.store = SecretStore(directory)
        self.admin_store = SecretStore(directory, "openai-admin-key.dpapi")
        self.github_store = SecretStore(directory,"github-token.dpapi")
        self.anthropic_store = SecretStore(directory,"anthropic-key.dpapi")
        self.claude = ClaudeModels(self.anthropic_store)
        self.local_ai_store = SecretStore(directory,"local-ai-key.dpapi")
        self.local_ai = LocalAIModels(directory, self.local_ai_store)
        self.account = AccountService()
        self.usage = UsageLedger(directory)
        self.settings = Settings(directory)
        self.vault = KnowledgeVault(directory)
        self.state_lock = threading.RLock()
        self.active_chats = set()
        self.origin = f"http://127.0.0.1:{self.server_port}"
        self.public_origin=public_origin or self.origin
        self.allowed_origins={self.origin,self.public_origin}
        self.allowed_hosts={urlsplit(o).netloc for o in self.allowed_origins}
        self.instance_id=str(uuid4());self.desktop_launcher=False
        try:
            self.agent = RunManager(self, directory)
            self.agent.router = ToolRouter(self.agent, directory, ROOT)
            self.agent.activate_workers()
            self.notifications = Notifications(self, directory)
            def _on_transition(run_id, status):
                self.notifications.enqueue(run_id, status)
                if hasattr(self.agent.router, 'automations'):
                    self.agent.router.automations.on_run_transition(run_id, status)
            self.agent.store.on_transition = _on_transition
        except Exception:
            if hasattr(self,'agent'):self.agent.close()
            super().server_close()
            raise

    def server_close(self):
        if hasattr(self, 'local_ai'):
            self.local_ai.close()
        if hasattr(self, 'agent'):
            self.agent.close()
        if hasattr(self, 'notifications'):
            self.notifications.close()
        super().server_close()

    def handle_error(self, *_):
        # Never dump request data, credentials, or upstream exceptions to a log.
        print("Request interrupted. Please retry in the browser.")


def create_server(port: int | None, directory: Path,**kwargs) -> ChatServer:
    """Bind directly: do not check availability and then race another process."""
    if port is not None:
        return ChatServer(port, directory,**kwargs)
    for candidate in range(3000, 5001):
        try:
            return ChatServer(candidate, directory,**kwargs)
        except OSError:
            continue
    raise OSError("No available local port in 3000-5000")


class Handler(BaseHTTPRequestHandler):
    server_version = "OpenAILocalChat/1.0"

    def setup(self):
        super().setup()
        self.connection.settimeout(200)

    def log_message(self, *_):
        pass

    def end_headers(self):
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Permissions-Policy", "camera=(), microphone=(), geolocation=()")
        self.send_header("Content-Security-Policy", "default-src 'none'; script-src 'self'; "
                         "style-src 'self' 'unsafe-inline'; img-src 'self' data:; "
                         "connect-src 'self'; frame-src 'self' http://127.0.0.1:* "+getattr(self.server,"preview_origin","")+"; font-src 'self'; base-uri 'none'; "
                         "frame-ancestors 'none'; form-action 'self'; object-src 'none'")
        super().end_headers()

    def send_sandboxed_html(self, data: bytes):
        """Serve an isolated HTML artifact intended ONLY for <iframe sandbox='allow-scripts'>."""
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "SAMEORIGIN")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header(
            "Content-Security-Policy",
            "default-src 'none'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; "
            "img-src data:; font-src data:; base-uri 'none'; frame-ancestors 'self'; object-src 'none'",
        )
        BaseHTTPRequestHandler.end_headers(self)
        if self.command != "HEAD":
            self.wfile.write(data)

    def json(self, value: dict, status: int = 200):
        if status==401 and self.server.auth.required and not self.server.auth.authorized(self.headers.get('Cookie')):
            value=dict(value,login_required=True)
        data = json.dumps(value, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(data)

    def session_cookie(self, token='', max_age=0):
        secure = '; Secure' if self.server.public_origin.startswith('https:') else ''
        self.send_header('Set-Cookie', 'gpt_local_session='+token+
                         f'; HttpOnly; SameSite=Strict; Path=/; Max-Age={max_age}'+secure)

    def guard(self, *, mutation=False):
        if self.headers.get("Host") not in self.server.allowed_hosts:
            raise AppError("허용되지 않은 접속 주소입니다. 127.0.0.1 주소를 사용하세요.", 403)
        if self.headers.get("Sec-Fetch-Site") == "cross-site":
            shell_navigation = (
                not mutation
                and self.command in ("GET", "HEAD")
                and urlsplit(self.path).path in SHELL_PAGES
                and self.headers.get("Sec-Fetch-Mode") == "navigate"
                and self.headers.get("Sec-Fetch-Dest") == "document"
            )
            if not shell_navigation:
                raise AppError("외부 사이트의 요청은 허용되지 않습니다.", 403)
        if mutation and (self.headers.get("Origin") not in self.server.allowed_origins or
                         self.headers.get("X-GPT-Request") != "1"):
            raise AppError("페이지를 새로고침한 뒤 다시 시도하세요.", 403)

    def read_json(self):
        if self.headers.get("Transfer-Encoding"):
            raise AppError("지원하지 않는 요청 형식입니다.")
        if self.headers.get("Content-Type", "").split(";")[0] != "application/json":
            raise AppError("JSON 형식으로 요청해야 합니다.", 415)
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            raise AppError("요청 크기가 올바르지 않습니다.") from None
        if not 0 < length <= MAX_BODY:
            raise AppError("요청이 비어 있거나 너무 큽니다.", 413)
        try:
            value = json.loads(self.rfile.read(length))
        except (ValueError, UnicodeError):
            raise AppError("JSON 데이터를 읽지 못했습니다.") from None
        if not isinstance(value, dict):
            raise AppError("JSON 객체가 필요합니다.")
        return value

    def models(self,refresh=False):
        if not self.server.claude.available() and not self.server.local_ai.available():
            return self.server.account.models(self.server.store,refresh=refresh)
        from account import utc_now
        result={'models':[],'fetched_at':utc_now().isoformat()}
        errors={}
        if self.server.store.path.exists():
            try:
                value=self.server.account.models(self.server.store,refresh=refresh)
                result=dict(value,models=[dict(model,provider='openai') for model in value['models']])
            except AppError as exc:errors['openai']=exc.message
        if self.server.claude.available():
            try:
                result['models'] += [dict(model,provider='anthropic') for model in self.server.claude.models(refresh)]
            except AppError as exc:errors['anthropic']=exc.message
        if self.server.local_ai.available():
            try:
                result['models'] += [dict(model,provider='local') for model in self.server.local_ai.models(refresh)]
            except AppError as exc:errors['local']=exc.message
        if errors:result['provider_errors']=errors
        return result

    def send_file(self, file: Path):
        if not file.is_file():
            raise AppError("파일을 찾을 수 없습니다.", 404)
        data = file.read_bytes()
        text_mimes = {".js": "text/javascript", ".css": "text/css",
                      ".html": "text/html", ".svg": "image/svg+xml"}
        binary_mimes = {".woff2": "font/woff2", ".woff": "font/woff", ".ttf": "font/ttf",
                        ".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg",
                        ".webp": "image/webp", ".gif": "image/gif"}
        if file.suffix in binary_mimes:
            content_type = binary_mimes[file.suffix]
        else:
            mime = text_mimes.get(file.suffix) or mimetypes.guess_type(file.name)[0] or "application/octet-stream"
            content_type = mime + ("; charset=utf-8" if mime.startswith("text/") or mime in ("image/svg+xml", "application/javascript") else "")
        self.send_response(200)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(data)

    def do_GET(self):
        try:
            self.guard()
            path = urlsplit(self.path).path
            if path in SHELL_PAGES:
                if path == "/" and not self.server.auth.authorized(self.headers.get("Cookie")):
                    self.send_response(303)
                    self.send_header("Location", "/login")
                    self.end_headers()
                else:
                    self.send_file(ROOT / "static" / SHELL_PAGES[path])
                return
            if self.command == "HEAD":
                self.send_error(501, "Unsupported method ('HEAD')")
                return
            if path=='/health':
                self.json({'app':APP_ID,'instance_id':self.server.instance_id,'ready':True});return
            if not path.startswith('/static/') and not self.server.auth.authorized(self.headers.get('Cookie')):
                raise AppError('로그인이 필요합니다.',401)
            if agent_api.get(self, path, parse_qs(urlsplit(self.path).query)):
                return
            if path == "/api/auth/sessions":
                self.json({'sessions': self.server.auth.sessions(self.headers.get('Cookie'))})
                return
            if path == "/api/settings":
                self.json(self.server.settings.load())
                return
            if path == "/api/notifications":
                self.json(self.server.notifications.settings())
                return
            if path == "/api/reasoning":
                model = parse_qs(urlsplit(self.path).query).get("model", [DEFAULT_MODEL])[0]
                try:
                    validate_model(model)
                    if provider_for(model)=='anthropic' and self.server.claude.available():
                        self.json(claude_profile(self.server.claude.details(model))[0])
                    else:self.json(reasoning_profile(model))
                except ValueError as exc:
                    raise AppError(str(exc)) from None
                return
            if path == "/api/models":
                self.json(self.models())
                return
            if path == "/api/providers/anthropic":
                self.json({"configured":self.server.claude.available()});return
            if path == "/api/providers/local":
                self.json(self.server.local_ai.public_settings());return
            if path == "/api/providers/local/status":
                q = parse_qs(urlsplit(self.path).query)
                model = q.get("model", [None])[0]
                probe = q.get("probe", ["1"])[0] != "0"
                force = q.get("force", ["0"])[0] == "1"
                self.json(self.server.local_ai.loader.status(model=model, probe=probe, force_probe=force));return
            if path == "/api/usage/local":
                self.json(self.server.usage.summary(parse_qs(urlsplit(self.path).query).get("period", ["current"])[0]))
                return
            if path == "/api/chats":
                with self.server.state_lock:
                    chats=self.server.vault.all()
                    chats=[self.server.vault.rollover(c['id']) if c['id'] not in self.server.active_chats and self.server.vault.needs_rollover(c) else c for c in chats]
                    listed=self.server.agent.router.catalog.listing(chats,None)
                    data = {"chats": [c for c in listed if not c['archived']], "active_chats": sorted(self.server.active_chats),
                            "preferences":[{k:c[k] for k in ('id','title','pinned','archived','preference_version')} for c in listed]}
                self.json(data)
                return
            if path == "/api/chats/get":
                query=parse_qs(urlsplit(self.path).query)
                chat_id = query.get("id", [None])[0]
                with self.server.state_lock:
                    chat=self.server.vault.get(chat_id)
                    if chat_id not in self.server.active_chats and self.server.vault.needs_rollover(chat):chat=self.server.vault.rollover(chat_id)
                    data = {"chat": self.server.agent.router.catalog.apply(chat),
                            "generating": chat_id in self.server.active_chats}
                    if query.get('message_id'):
                        _,_,index=self.server.vault.message(chat_id,query['message_id'][0])
                        if index<self.server.vault.history.count(data['chat']):data['history_page']=self.server.vault.page(chat_id,max(0,index-5),20)
                self.json(data)
                return
            if path=='/api/chats/history':
                query=parse_qs(urlsplit(self.path).query)
                try:offset=int(query.get('offset',['0'])[0]);limit=int(query.get('limit',['40'])[0])
                except ValueError:raise AppError('대화 기록 범위를 확인하세요.') from None
                if not 1<=limit<=100:raise AppError('한 번에 최대 100개 메시지를 읽을 수 있습니다.')
                self.json(self.server.vault.page(query.get('id',[None])[0],offset,limit));return
            if path=='/api/chats/export':
                chat_id=parse_qs(urlsplit(self.path).query).get('id',[None])[0]
                chunks=self.server.vault.export(chat_id);first=next(chunks)
                self.send_response(200);self.send_header('Content-Type','text/markdown; charset=utf-8')
                self.send_header('Content-Disposition','attachment; filename="gpt-local-'+identifier(chat_id)+'.md"')
                self.send_header('Connection','close');self.end_headers();self.close_connection=True
                self.wfile.write(first)
                for chunk in chunks:self.wfile.write(chunk)
                return
            if path == "/api/knowledge":
                self.json(self.server.vault.graph())
                return
            if path == "/api/status":
                configured, vault_error = False, None
                if self.server.store.path.exists():
                    try:
                        self.server.store.load()
                        configured = True
                    except AppError as exc:
                        vault_error = exc.message
                settings = self.server.settings.load()
                key_backend = {'MacKeychain': 'macOS Keychain', 'LinuxEncryptedStore': 'AES-GCM encrypted files'}.get(
                    type(self.server.store.backend).__name__, 'Windows DPAPI' if os.name == 'nt' else 'Unavailable',
                )
                self.json({"app": APP_ID, **settings,
                           "configured": configured, "anthropic_configured":self.server.claude.available(),
                           "local_configured": self.server.local_ai.available(),
                           "local_ai": self.server.local_ai.public_settings(),
                           "vault_error": vault_error,
                           "admin_configured": self.server.admin_store.path.exists(),
                           "storage": {"key_backend": key_backend, "data_directory": str(self.server.vault.root),
                                       "chat_format": "Markdown", "server_hosted": self.server.public_origin != self.server.origin}})
                return
            if not path.startswith("/static/"):
                raise AppError("파일을 찾을 수 없습니다.", 404)
            file = (ROOT / path.lstrip("/")).resolve()
            if not file.is_relative_to((ROOT / "static").resolve()):
                raise AppError("파일을 찾을 수 없습니다.", 404)
            self.send_file(file)
        except (AppError, VaultError) as exc:
            self.json({"error": exc.message}, exc.status)
        except (BrokenPipeError, ConnectionResetError):
            pass
        except ValueError:
            self.json({"error": "모델 설정 파일을 읽지 못했습니다. data/settings.json을 확인하세요."}, 422)
        except OSError:
            self.json({"error": "로컬 대화 파일을 읽거나 저장하지 못했습니다. 폴더 접근 권한을 확인하세요."}, 500)

    do_HEAD = do_GET

    def do_POST(self):
        try:
            self.guard(mutation=True)
            path=urlsplit(self.path).path
            if path=='/api/auth/login':
                if int(self.headers.get('Content-Length','0'))>8192:raise AppError('요청이 너무 큽니다.',413)
                token=self.server.auth.login(self.read_json().get('password'), self.headers.get('User-Agent'))
                self.send_response(200);self.send_header('Content-Type','application/json')
                self.session_cookie(token, SESSION_SECONDS)
                self.end_headers();self.wfile.write(b'{"ok":true}');return
            if not self.server.auth.authorized(self.headers.get('Cookie')):raise AppError('로그인이 필요합니다.',401)
            if path=='/api/auth/password':
                if int(self.headers.get('Content-Length','0'))>16384:raise AppError('요청이 너무 큽니다.',413)
                body=self.read_json()
                self.server.auth.change_password(body.get('current_password'),body.get('new_password'),body.get('confirmation'))
                payload=b'{"ok":true}'
                self.send_response(200);self.send_header('Content-Type','application/json');self.send_header('Content-Length',str(len(payload)))
                self.session_cookie()
                self.end_headers();self.wfile.write(payload);return
            if path in ('/api/auth/logout', '/api/auth/sessions/revoke'):
                if int(self.headers.get('Content-Length', '0')) > 8192:
                    raise AppError('요청이 너무 큽니다.', 413)
                body = self.read_json()
                cookie = self.headers.get('Cookie')
                if path == '/api/auth/logout':
                    self.server.auth.logout(cookie)
                    current = True
                else:
                    current = self.server.auth.revoke(cookie, body.get('id'), others=body.get('others') is True)
                payload = json.dumps({'current': current}).encode()
                self.send_response(200)
                if current:
                    self.session_cookie()
                self.send_header('Content-Type', 'application/json')
                self.send_header('Content-Length', str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)
                return
            body = self.read_json()
            path = urlsplit(self.path).path
            if agent_api.post(self, path, body):
                return
            if path == "/api/notifications":
                self.json(self.server.notifications.save(body))
            elif path == "/api/notifications/test":
                self.server.notifications.send("GPT Local", "test")
                self.json({"ok": True})
            elif path == "/api/settings":
                try:
                    current_settings = self.server.settings.load()
                    model=body.get("model", current_settings["model"])
                    effort=body.get("reasoning_effort", current_settings.get("reasoning_effort", "default"))
                    if ("model" in body or "reasoning_effort" in body) and provider_for(model)=='anthropic':
                        validate_model(model)
                        details=self.server.claude.details(model)
                        if effort!='default' and effort not in claude_profile(details)[0]['levels']:
                            raise AppError('선택한 Claude 모델에서 지원되는 추론 수준을 선택하세요.')
                    settings = self.server.settings.save(body)
                except ValueError as exc:
                    raise AppError(str(exc)) from None
                self.json(settings)
            elif path == "/api/chats/save":
                chat = body.get("chat")
                with self.server.state_lock:
                    if isinstance(chat, dict) and isinstance(chat.get("id"), str) and chat["id"] in self.server.active_chats:
                        raise AppError("이 대화의 응답을 생성 중입니다. 완료 후 저장하세요.", 409)
                    if isinstance(chat,dict) and isinstance(chat.get('id'),str) and self.server.agent.router.catalog.archived(chat['id']):
                        raise AppError('보관한 대화입니다. 복원 후 이어서 사용하세요.',409)
                    saved, warning = self.server.vault.save(chat)
                self.json({"chat": self.server.agent.router.catalog.apply(saved), "warning": warning})
            elif path == "/api/chats/archive":
                targets = body.get("chats", [])
                with self.server.state_lock:
                    if not isinstance(targets, list):
                        raise AppError("대화 목록을 확인하세요.")
                    if any(isinstance(c, dict) and isinstance(c.get("id"), str) and c["id"] in self.server.active_chats for c in targets):
                        raise AppError("생성 중인 대화는 삭제할 수 없습니다.", 409)
                    warning = self.server.vault.archive(targets)
                self.json({"ok": True, "warning": warning})
            elif path == "/api/knowledge/search":
                query = body.get("query")
                if not isinstance(query, str) or len(query) > 8000:
                    raise AppError("검색어는 8000자 이하로 입력하세요.")
                self.json({"sources": self.server.vault.search(query, body.get("exclude"))})
            elif path == "/api/knowledge/concepts":
                self.json(self.server.vault.set_definitions(body.get("concepts")))
            elif path == "/api/key":
                with self.server.account.model_lock:
                    self.server.store.save(body.get("key"))
                    self.server.account.model_cache = None
                self.json({"ok": True})
            elif path == "/api/key/delete":
                with self.server.account.model_lock:
                    self.server.store.delete()
                    self.server.account.model_cache = None
                self.json({"ok": True})
            elif path == "/api/models":
                self.json(self.models(refresh=True))
            elif path == "/api/providers/anthropic":
                key=validate_key(body.get('key'))
                if not key.startswith('sk-ant-'):raise AppError('Anthropic API 키 형식을 확인하세요.')
                from agent.anthropic import read_object
                read_object(key,'/models?limit=1')
                self.server.anthropic_store.save(key)
                self.server.claude.reset()
                self.json({"configured":True})
            elif path == "/api/providers/anthropic/delete":
                self.server.anthropic_store.delete()
                self.server.claude.reset()
                self.json({"configured":False})
            elif path == "/api/providers/local":
                self.json(self.server.local_ai.save(body))
            elif path == "/api/providers/local/test":
                self.json(self.server.local_ai.test_connection(body))
            elif path == "/api/providers/local/load":
                self.json(self.server.local_ai.loader.start_load(body.get("model"), force=body.get("force") is True))
            elif path == "/api/providers/local/unload":
                self.json(self.server.local_ai.loader.unload(body.get("model")))
            elif path == "/api/providers/local/cancel":
                self.json(self.server.local_ai.loader.cancel())
            elif path == "/api/providers/local/delete":
                self.json(self.server.local_ai.delete())
            elif path == "/api/admin-key":
                with self.server.account.org_lock:
                    self.server.admin_store.save(body.get("key"))
                    self.server.account.org_cache = None
                self.json({"ok": True})
            elif path == "/api/admin-key/delete":
                with self.server.account.org_lock:
                    self.server.admin_store.delete()
                    self.server.account.org_cache = None
                self.json({"ok": True})
            elif path == "/api/usage/organization":
                refresh = body.get("refresh", False)
                if type(refresh) is not bool:
                    raise AppError("새로고침 설정이 올바르지 않습니다.")
                self.json(self.server.account.organization(self.server.admin_store, refresh))
            elif path == "/api/chat":
                streaming = body.get("stream", True)
                if not isinstance(streaming, bool):
                    raise AppError("스트리밍 설정이 올바르지 않습니다.")
                record, reserved = None, None
                try:
                    settings = self.server.settings.load()
                    model = settings["model"]
                    effort = settings["reasoning_effort"]
                    if body.get("chat_id") is not None:
                        chat_id = identifier(body["chat_id"])
                        with self.server.state_lock:
                            if self.server.agent.router.catalog.archived(chat_id):raise AppError('보관한 대화입니다. 복원 후 이어서 사용하세요.',409)
                            if chat_id in self.server.active_chats:
                                raise AppError("이 대화의 응답을 생성 중입니다. 다른 대화를 사용할 수 있습니다.", 409)
                            record = GenerationRecord(self.server.vault, chat_id,
                                                      body.get("answer_id"), body.get("revision"))
                            reserved = record.chat["id"]
                            self.server.active_chats.add(reserved)
                            model = record.chat["model"]
                            effort = record.chat["reasoning_effort"]
                            record.answer.update(model=model, reasoning_effort=effort)
                        from agent.annotations import format_annotations_for_model
                        def _legacy_msg(m):
                            text = format_annotations_for_model(m["content"], m.get("annotations")) if m["role"] == "user" and m.get("annotations") else m["content"]
                            if m["role"] == "user" and m.get("attachments"):
                                return self.server.agent.router.attachments.build_model_message(m["role"], text, m.get("attachments"), multimodal=False)
                            return {"role": m["role"], "content": text}
                        messages = validate_messages([
                            _legacy_msg(m)
                            for m in record.chat["messages"][:-1]
                            if m["role"] == "user" or m["status"] == "complete"])
                        if type(body.get("use_knowledge", True)) is not bool:
                            raise AppError("공유 지식 설정이 올바르지 않습니다.")
                        if body.get("use_knowledge", True):
                            sources = self.server.vault.search(messages[-1]["content"], record.chat["id"])
                            enriched = add_references(messages, sources)
                            if sum(len(m["content"]) for m in enriched) <= MAX_TEXT:
                                messages = enriched
                                record.answer["sources"] = sources
                    else:
                        # Compatibility with earlier clients; the current UI always uses saved chats.
                        messages = validate_messages(body.get("messages"))
                        try:
                            model = validate_model(body.get("model", model))
                            effort = body.get("reasoning_effort", settings["reasoning_by_model"].get(model, "default"))
                        except ValueError as exc:
                            raise AppError(str(exc)) from None
                    try:
                        validate_effort(effort, model)
                    except ValueError as exc:
                        raise AppError(str(exc)) from None
                    if provider_for(model) in ('anthropic', 'local'):
                        self.provider_chat(messages,streaming,record,model,settings["max_output_tokens"],effort)
                    else:self.chat(self.server.store.load(),messages,streaming,record,model,settings["max_output_tokens"],effort)
                except (AppError, VaultError) as exc:
                    if record and not record.finished:
                        record.finish("failed", exc.message)
                    raise
                finally:
                    try:
                        if record and not record.finished:
                            record.finish("interrupted", "응답 연결이 중단되었습니다. 미완성 응답은 공유 검색에서 제외됩니다.")
                    finally:
                        if reserved:
                            with self.server.state_lock:
                                self.server.active_chats.discard(reserved)
            else:
                raise AppError("요청 경로를 찾을 수 없습니다.", 404)
        except (AppError, VaultError) as exc:
            self.json({"error": exc.message}, exc.status)
        except (BrokenPipeError, ConnectionResetError):
            pass
        except ValueError:
            self.json({"error": "모델 설정 파일을 읽지 못했습니다. data/settings.json을 확인하세요."}, 422)
        except OSError:
            self.json({"error": "로컬 파일을 처리하지 못했습니다. 폴더 쓰기 권한을 확인하세요."}, 500)

    def provider_chat(self,messages,streaming,record,model,limit,effort):
        prov = provider_for(model)
        if prov == 'anthropic':
            self.server.claude.key()
        elif not self.server.local_ai.available():
            raise AppError('먼저 설정에서 로컬 AI 서버를 활성화하고 저장하세요.', 401)
        self.send_response(200)
        self.send_header('Content-Type','application/x-ndjson; charset=utf-8')
        self.send_header('Connection','close')
        self.end_headers()
        self.close_connection=True

        def emit(item):
            self.wfile.write((json.dumps(item,ensure_ascii=False)+'\n').encode())
            self.wfile.flush()

        def delta(text):
            if record:record.parts.append(text)
            if streaming:emit({'type':'delta','content':text})

        try:
            if record:emit({'type':'memory','sources':record.answer['sources']})
            emit({'type':'model','model':model,'provider':prov,'reasoning_effort':effort})
            result=self.server.agent.transport.generate(messages,
                {'model':model,'reasoning_effort':effort,'max_output_tokens':limit},[],
                'Answer the user clearly and accurately.',delta,lambda:False,lambda _:None)
            if not streaming:emit({'type':'delta','content':result['text']})
            self.server.usage.record(prov+':'+result['id'],model,result['usage'],'chat')
            item={'type':'done','model':model,'provider':prov,'usage':result['usage']}
            if record:
                if not record.parts:record.parts.append(result['text'])
                record.answer.update(model=model,provider=prov,usage=result['usage'])
                item.update(revision=record.finish('complete'),warning=record.warning)
            emit(item)
        except (BrokenPipeError,ConnectionResetError):
            return
        except (AppError,VaultError) as exc:
            if record and not record.finished:record.finish('failed',exc.message)
            receipt=getattr(exc,'receipt',None)
            if receipt:self.server.usage.record(prov+':'+receipt['id'],model,receipt['usage'],'chat')
            emit({'type':'error','error':exc.message})

    def chat(self, key, messages, streaming, record=None, model=DEFAULT_MODEL, max_output_tokens=16384, reasoning_effort="default"):
        receipt_id = str(uuid4())
        with openai_request(key, messages, streaming, model, max_output_tokens, reasoning_effort) as upstream:
            self.send_response(200)
            self.send_header("Content-Type", "application/x-ndjson; charset=utf-8")
            self.send_header("Connection", "close")
            self.end_headers()
            self.close_connection = True

            def emit(value):
                if record and value.get("type") == "delta":
                    record.parts.append(value["content"])
                self.wfile.write((json.dumps(value, ensure_ascii=False) + "\n").encode("utf-8"))
                self.wfile.flush()

            def save_failure(note):
                if record and not record.finished:
                    try:
                        record.finish("failed", note)
                    except (VaultError, OSError):
                        record.finished = True
                        return "대화 파일 저장에 실패했습니다. 화면의 응답을 내보내기로 보관하고 저장소를 확인하세요."
                return note

            try:
                if record:
                    emit({"type": "memory", "sources": record.answer["sources"]})
                emit({"type": "model", "model": model, "reasoning_effort": reasoning_effort})
                for item in response_events(upstream, streaming):
                    if item["type"] == "done":
                        actual_model = item.get("model") or model
                        validate_model(actual_model)
                        item["model"] = actual_model
                        usage_warning = ""
                        try:
                            self.server.usage.record(receipt_id, actual_model, item.get("usage", {}), "chat")
                        except (sqlite3.Error, AppError):
                            usage_warning = "토큰 사용량의 로컬 기록에 실패했습니다."
                        if record:
                            record.answer.update(model=actual_model, usage=item.get("usage", {}))
                            notes = {"length": "응답 길이 제한에 도달했습니다. 이어서 작성해 달라고 요청하거나 출력 토큰을 늘리세요.",
                                     "content_filter": "모델의 콘텐츠 필터에 의해 일부 응답이 제한되었습니다."}
                            item["revision"] = record.finish("complete", notes.get(item.get("finish_reason"), ""))
                            item["warning"] = record.warning
                        if usage_warning:
                            item["warning"] = " ".join(filter(None, (item.get("warning"), usage_warning)))
                        emit(item)
                    else:
                        emit(item)
            except (BrokenPipeError, ConnectionResetError):
                return
            except (AppError, VaultError) as exc:
                emit({"type": "error", "error": save_failure(exc.message)})
            except (ValueError, KeyError, IndexError, TypeError, UnicodeError, OSError, AttributeError):
                emit({"type": "error", "error": save_failure("응답을 읽는 중 연결 또는 형식 오류가 발생했습니다. 다시 시도하세요.")})


def main():
    if sys.argv[1:2] == ['acp']:
        from agent.acp import main as run_acp
        return run_acp(sys.argv[2:], ChatServer)
    if sys.argv[1:2] == ['run']:
        from agent.headless import main as run_headless
        return run_headless(sys.argv[2:], create_server)
    parser = argparse.ArgumentParser(description="Local GPT Local")
    parser.add_argument("--port", type=int, default=None,
                        help="Optional fixed port; default: a free port in 3000-5000")
    parser.add_argument("--data-dir", type=Path, default=default_data_dir())
    parser.add_argument("--no-browser", action="store_true")
    parser.add_argument("--host",default="127.0.0.1")
    parser.add_argument("--public-origin",default=None)
    args = parser.parse_args()
    if args.port is not None and not 1024 <= args.port <= 65535:
        parser.error("Port must be between 1024 and 65535.")
    try:
        server = create_server(args.port, args.data_dir.resolve(),host=args.host,public_origin=args.public_origin)
    except AppError as exc:
        print(exc.message,flush=True)
        return 1
    except OSError:
        print(f"Port {args.port} is unavailable." if args.port else
              "No available local port in 3000-5000. Close an old server and try again.")
        return 1
    # A launcher fallback termination must also close this app's browser driver
    # and descendants. The OS closes the job handle when this process exits.
    process_job=WindowsJob(SimpleNamespace(_handle=-1))
    server.process_job_bound=bool(process_job.handle)
    print(f"GPT Local: {server.origin}\nConfigure your OpenAI API key and model in the browser.\nPress Ctrl+C to stop.", flush=True)
    if not args.no_browser:
        threading.Timer(0.5, lambda: webbrowser.open(server.origin)).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nServer stopped.")
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
