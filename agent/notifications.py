"""Optional browser preferences and bounded, private webhook delivery."""
import http.client
import json
from pathlib import Path
from queue import Empty, Full, Queue
import sqlite3
import threading
from urllib.parse import urlencode, urlsplit

from provider import APIError
from knowledge import VaultError
from secure_backends import private_write
from .files import redact, register_secret
from .web import connection, destination

EVENTS = ('completed', 'failed', 'waiting_approval')


class Notifications:
    def __init__(self, server, directory):
        self.server = server
        self.path = Path(directory) / 'notifications.json'
        self.secret = server.secret_backend('notification-webhook.dpapi')
        self.lock = threading.RLock()
        self.queue = Queue(100)
        self.stopping = threading.Event()
        self.worker = threading.Thread(target=self.deliver, name='notification-webhook', daemon=True)
        self.worker.start()

    def settings(self):
        with self.lock:
            try:
                data = json.loads(self.path.read_text(encoding='utf-8'))
            except FileNotFoundError:
                data = {}
            except (OSError, ValueError) as exc:
                raise APIError('알림 설정을 읽지 못했습니다.', 503) from exc
            return {name: data.get(name, []) for name in ('browser_events', 'webhook_events')} | {
                'webhook_configured': self.secret.path.exists(),
            }

    def save(self, data):
        selections = {}
        for key in ('browser_events', 'webhook_events'):
            value = data.get(key)
            if not isinstance(value, list) or len(value) > len(EVENTS) or any(event not in EVENTS for event in value):
                raise APIError('알림을 받을 이벤트를 선택하세요.')
            selections[key] = [event for event in EVENTS if event in value]
        url = data.get('webhook_url', '')
        remove = data.get('remove_url', False)
        if not isinstance(url, str) or type(remove) is not bool or (url and remove):
            raise APIError('웹훅 주소를 확인하세요.')
        if url:
            url = url.strip()
            self.checked_url(url)
        with self.lock:
            if url:
                self.secret.save(url)
                register_secret(url)
            elif remove and self.secret.path.exists():
                self.secret.delete()
            private_write(self.path, json.dumps(selections).encode())
            return self.settings()

    @staticmethod
    def checked_url(url):
        try:
            parsed = urlsplit(url)
            if (len(url) > 4096 or parsed.scheme != 'https' or not parsed.hostname or parsed.fragment
                    or parsed.username or parsed.password or any(ord(char) <= 32 for char in url)):
                raise ValueError()
        except (TypeError, ValueError):
            raise APIError('공개 HTTPS 웹훅 주소를 입력하세요.') from None
        return parsed

    def enqueue(self, run_id, status):
        if status in EVENTS and not self.stopping.is_set():
            try:
                if self.settings()['webhook_configured']:
                    self.queue.put_nowait((run_id, status))
            except (Full, APIError):
                pass

    def deliver(self):
        while not self.stopping.is_set():
            try:
                value = self.queue.get(timeout=.2)
            except Empty:
                continue
            if value is None:
                self.queue.task_done()
                return
            run_id, status = value
            try:
                settings = self.settings()
                if status not in settings['webhook_events'] or not settings['webhook_configured']:
                    continue
                run = self.server.agent.store.get(run_id)
                chat = self.server.vault.get(run['chat_id'])
                self.send(redact(chat['title']), status, '/?' + urlencode({'chat_id': chat['id']}))
            except (APIError, VaultError, OSError, sqlite3.Error):
                try:
                    self.server.agent.store.event(run_id, 'notification.failed', {'status': status})
                except sqlite3.Error:
                    pass
            finally:
                self.queue.task_done()

    def send(self, title, status, path='/'):
        with self.lock:
            if not self.secret.path.exists():
                raise APIError('웹훅 주소를 먼저 저장하세요.')
            url = self.secret.load()
        register_secret(url)
        self.checked_url(url)
        try:
            parsed, ip, port = destination(url)
            conn = connection(parsed, ip, port)
            conn.timeout = 5
            try:
                route = (parsed.path or '/') + ('?' + parsed.query if parsed.query else '')
                link = self.server.public_origin + path
                body = json.dumps({'title': title, 'status': status, 'link': link}, ensure_ascii=False).encode()
                conn.request('POST', route, body=body, headers={'Content-Type': 'application/json'})
                response = conn.getresponse()
                if not 200 <= response.status < 300:
                    raise APIError('웹훅 응답을 확인하세요. HTTP ' + str(response.status), 502)
            finally:
                conn.close()
        except (OSError, http.client.HTTPException, ValueError):
            raise APIError('웹훅 연결에 실패했습니다.', 502) from None

    def close(self):
        self.stopping.set()
        try:
            self.queue.put_nowait(None)
        except Full:
            pass
        self.worker.join(timeout=.5)
