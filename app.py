"""Local-only ChatGPT chat. Python 3.10+, Windows, no pip dependencies."""
from __future__ import annotations

import argparse
import ctypes
from ctypes import wintypes
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import mimetypes
import os
from pathlib import Path
import socket
import sqlite3
import tempfile
import threading
from urllib.parse import parse_qs, urlsplit
import webbrowser
from uuid import uuid4
from knowledge import KnowledgeVault, GenerationRecord, VaultError, add_references, identifier
from config import DEFAULT_MODEL, Settings, validate_model, validate_effort, reasoning_profile
from account import AccountService, UsageLedger
from provider import API_URL, APIError as AppError, openai_request, response_events
from agent.runner import RunManager
from agent import api as agent_api
from agent.tools import ToolRouter
from agent.processes import WindowsJob
from types import SimpleNamespace

MODEL = DEFAULT_MODEL
ROOT = Path(__file__).resolve().parent
MAX_BODY = 12_000_000
MAX_TEXT = 1_000_000
APP_ID = "openai-local-chat-v1"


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


class SecretStore:
    def __init__(self, directory: Path, filename="openai-key.dpapi"):
        self.path = directory / filename
        self.lock = threading.RLock()

    def load(self) -> str:
        with self.lock:
            if not self.path.exists():
                raise AppError("먼저 설정에서 OpenAI API 키를 저장하세요.", 401)
            try:
                return validate_key(dpapi(self.path.read_bytes(), decrypt=True).decode("utf-8"))
            except (OSError, UnicodeError):
                raise AppError("저장된 키를 읽지 못했습니다. 설정에서 키를 다시 저장하세요.", 503) from None

    def save(self, value: object):
        key = validate_key(value)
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


class ChatServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = False

    def server_bind(self):
        if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
            self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        super().server_bind()

    def __init__(self, port: int, directory: Path):
        super().__init__(("127.0.0.1", port), Handler)
        self.store = SecretStore(directory)
        self.admin_store = SecretStore(directory, "openai-admin-key.dpapi")
        self.account = AccountService()
        self.usage = UsageLedger(directory)
        self.settings = Settings(directory)
        self.vault = KnowledgeVault(directory)
        self.state_lock = threading.RLock()
        self.active_chats = set()
        self.origin = f"http://127.0.0.1:{self.server_port}"
        try:
            self.agent = RunManager(self, directory)
            self.agent.router = ToolRouter(self.agent, directory, ROOT)
        except Exception:
            if hasattr(self,'agent'):self.agent.close()
            super().server_close()
            raise

    def server_close(self):
        if hasattr(self, 'agent'):
            self.agent.close()
        super().server_close()

    def handle_error(self, *_):
        # Never dump request data, credentials, or upstream exceptions to a log.
        print("Request interrupted. Please retry in the browser.")


def create_server(port: int | None, directory: Path) -> ChatServer:
    """Bind directly: do not check availability and then race another process."""
    if port is not None:
        return ChatServer(port, directory)
    for candidate in range(3000, 5001):
        try:
            return ChatServer(candidate, directory)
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
                         "connect-src 'self'; frame-src http://127.0.0.1:*; font-src 'self'; base-uri 'none'; "
                         "frame-ancestors 'none'; form-action 'self'; object-src 'none'")
        super().end_headers()

    def json(self, value: dict, status: int = 200):
        data = json.dumps(value, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def guard(self, *, mutation=False):
        if self.headers.get("Host") != urlsplit(self.server.origin).netloc:
            raise AppError("허용되지 않은 접속 주소입니다. 127.0.0.1 주소를 사용하세요.", 403)
        if self.headers.get("Sec-Fetch-Site") == "cross-site":
            raise AppError("외부 사이트의 요청은 허용되지 않습니다.", 403)
        if mutation and (self.headers.get("Origin") != self.server.origin or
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

    def do_GET(self):
        try:
            self.guard()
            path = urlsplit(self.path).path
            if agent_api.get(self, path, parse_qs(urlsplit(self.path).query)):
                return
            if path == "/api/settings":
                self.json(self.server.settings.load())
                return
            if path == "/api/reasoning":
                model = parse_qs(urlsplit(self.path).query).get("model", [DEFAULT_MODEL])[0]
                try:
                    self.json(reasoning_profile(model))
                except ValueError as exc:
                    raise AppError(str(exc)) from None
                return
            if path == "/api/models":
                self.json(self.server.account.models(self.server.store))
                return
            if path == "/api/usage/local":
                self.json(self.server.usage.summary())
                return
            if path == "/api/chats":
                with self.server.state_lock:
                    listed=self.server.agent.router.catalog.listing(self.server.vault.all(),None)
                    data = {"chats": [c for c in listed if not c['archived']], "active_chats": sorted(self.server.active_chats),
                            "preferences":[{k:c[k] for k in ('id','title','pinned','archived','preference_version')} for c in listed]}
                self.json(data)
                return
            if path == "/api/chats/get":
                chat_id = parse_qs(urlsplit(self.path).query).get("id", [None])[0]
                with self.server.state_lock:
                    data = {"chat": self.server.agent.router.catalog.apply(self.server.vault.get(chat_id)),
                            "generating": chat_id in self.server.active_chats}
                self.json(data)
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
                self.json({"app": APP_ID, **settings,
                           "configured": configured, "vault_error": vault_error})
                return
            if path == "/":
                file = ROOT / "static" / "index.html"
            elif path.startswith("/static/"):
                file = (ROOT / path.lstrip("/")).resolve()
                if not file.is_relative_to(ROOT / "static"):
                    raise AppError("파일을 찾을 수 없습니다.", 404)
            else:
                raise AppError("파일을 찾을 수 없습니다.", 404)
            if not file.is_file():
                raise AppError("파일을 찾을 수 없습니다.", 404)
            data = file.read_bytes()
            mime = {".js": "text/javascript", ".css": "text/css",
                    ".html": "text/html", ".svg": "image/svg+xml"}.get(file.suffix)
            self.send_response(200)
            self.send_header("Content-Type", (mime or mimetypes.guess_type(file.name)[0] or
                                             "application/octet-stream") + "; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
        except (AppError, VaultError) as exc:
            self.json({"error": exc.message}, exc.status)
        except (BrokenPipeError, ConnectionResetError):
            pass
        except ValueError:
            self.json({"error": "모델 설정 파일을 읽지 못했습니다. data/settings.json을 확인하세요."}, 422)
        except OSError:
            self.json({"error": "로컬 대화 파일을 읽거나 저장하지 못했습니다. 폴더 접근 권한을 확인하세요."}, 500)

    def do_POST(self):
        try:
            self.guard(mutation=True)
            body = self.read_json()
            path = urlsplit(self.path).path
            if agent_api.post(self, path, body):
                return
            if path == "/api/settings":
                try:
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
                self.json(self.server.account.models(self.server.store, refresh=True))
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
                key = self.server.store.load()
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
                        messages = validate_messages([
                            {"role": m["role"], "content": m["content"]}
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
                    self.chat(key, messages, streaming, record, model, settings["max_output_tokens"], effort)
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
                            self.server.usage.record(receipt_id, actual_model, item.get("usage", {}))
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
    parser = argparse.ArgumentParser(description="Local GPT Local")
    parser.add_argument("--port", type=int, default=None,
                        help="Optional fixed port; default: a free port in 3000-5000")
    parser.add_argument("--data-dir", type=Path, default=ROOT / "data")
    parser.add_argument("--no-browser", action="store_true")
    args = parser.parse_args()
    if os.name != "nt":
        parser.error("Windows is required for current-user DPAPI key storage.")
    if args.port is not None and not 1024 <= args.port <= 65535:
        parser.error("Port must be between 1024 and 65535.")
    try:
        server = create_server(args.port, args.data_dir.resolve())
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
