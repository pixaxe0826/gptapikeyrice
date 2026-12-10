import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch
from urllib.parse import urlsplit

from agent.notifications import Notifications
from provider import APIError


class NotificationTests(unittest.TestCase):
    def test_webhook_settings_hide_secret_and_payload_is_bounded(self):
        with TemporaryDirectory() as tmp:
            secret_path = Path(tmp) / 'fake-secret'
            backend = SimpleNamespace(path=secret_path, save=secret_path.write_text,
                                      load=secret_path.read_text, delete=secret_path.unlink)
            server = SimpleNamespace(secret_backend=lambda filename: backend, public_origin='https://example.test')
            notifications = Notifications(server, tmp)
            self.addCleanup(notifications.close)
            config = {'browser_events': ['failed'], 'webhook_events': ['completed'],
                      'webhook_url': 'https://example.test/secret-webhook?q=disposable-secret'}
            result = notifications.save(config)
            self.assertTrue(result['webhook_configured'])
            self.assertNotIn(config['webhook_url'], notifications.path.read_text())
            self.assertNotIn('webhook_url', result)
            response = Mock()
            response.getresponse.return_value.status = 204
            with patch('agent.notifications.destination', return_value=(urlsplit(config['webhook_url']), '8.8.8.8', 443)), \
                    patch('agent.notifications.connection', return_value=response):
                notifications.send('Title', 'completed', '/?chat_id=fixture')
            self.assertEqual(json.loads(response.request.call_args.kwargs['body']), {
                'title': 'Title', 'status': 'completed', 'link': 'https://example.test/?chat_id=fixture',
            })
            with self.assertRaises(APIError):
                notifications.save({**config, 'webhook_url': 'http://127.0.0.1/'})
            with patch('agent.web.socket.getaddrinfo', return_value=[(None, None, None, None, ('127.0.0.1', 443))]):
                with self.assertRaises(APIError):
                    notifications.send('Title', 'completed')
