"""Tests for first-class chat file attachments (storage, vault persistence, preview, and model delivery)."""
import base64
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import time
from unittest import TestCase
from uuid import uuid4
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app import ChatServer
from agent.store import TERMINAL
from provider import APIError


def make_response(model='gpt-6.1-sol', text='ok'):
    ident = uuid4().hex
    return {
        'id': ident,
        'items': [{'type': 'message', 'role': 'assistant', 'content': [{'type': 'output_text', 'text': text}]}],
        'calls': [],
        'text': text,
        'model': model,
        'usage': {'input_tokens': 10, 'output_tokens': 5, 'total_tokens': 15},
    }


# Valid minimal 1x1 PNG
TINY_PNG = base64.b64decode(
    'iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII='
)


class AttachmentTests(TestCase):
    def setUp(self):
        self.folder = self.enterContext(TemporaryDirectory())
        self.server = ChatServer(0, Path(self.folder))
        self.addCleanup(self.server.server_close)
        self.manager = self.server.agent
        self.router = self.manager.router
        self.router.organizer.set_enabled(False)
        self.store = self.router.attachments

    def test_save_preview_security_and_vault_roundtrip(self):
        # Secret file must be blocked
        with self.assertRaises(APIError):
            self.store.save({'name': '.env', 'data': base64.b64encode(b'SECRET=1').decode(), 'mime': 'text/plain'})

        md_bytes = '# 설계 문서\n\n핵심 요구사항 목록입니다.\n'.encode('utf-8')
        md_att = self.store.save({
            'name': 'design.md',
            'data': base64.b64encode(md_bytes).decode(),
            'mime': 'text/markdown',
        })
        self.assertEqual(md_att['kind'], 'text')
        self.assertEqual(md_att['name'], 'design.md')

        prev = self.store.preview(md_att['id'])
        self.assertFalse(prev['binary'])
        self.assertIn('# 설계 문서', prev['text'])

        png_att = self.store.save({
            'name': 'diagram.png',
            'data': base64.b64encode(TINY_PNG).decode(),
            'mime': 'image/png',
        })
        self.assertEqual(png_att['kind'], 'image')
        self.assertTrue(self.store.preview(png_att['id'])['image'])

        # Vault must persist attachments losslessly WITHOUT polluting user content (even with empty prompt text!)
        chat_id, u1, a1 = str(uuid4()), str(uuid4()), str(uuid4())
        chat = {
            'id': chat_id,
            'title': 'design.md',
            'model': 'gpt-6.1-sol',
            'reasoning_effort': 'medium',
            'run_mode': 'act',
            'messages': [
                {
                    'id': u1,
                    'role': 'user',
                    'content': '',
                    'attachments': [{k: md_att[k] for k in ('id', 'name', 'size', 'mime', 'kind')}],
                    'status': 'complete',
                },
                {'id': a1, 'role': 'assistant', 'content': '확인했습니다.', 'status': 'complete'},
            ],
        }
        saved, _ = self.server.vault.save(chat)
        reloaded = self.server.vault.get(saved['id'])
        self.assertEqual(reloaded['messages'][0]['content'], '')
        self.assertEqual(reloaded['messages'][0]['attachments'][0]['name'], 'design.md')
        self.assertEqual(reloaded['messages'][0]['attachments'][0]['id'], md_att['id'])

    def test_runner_delivers_markdown_and_image_attachments_without_pasting_into_user_text(self):
        project = self.router.projects.create('Attach Project')['id']
        md_att = self.store.save({
            'name': 'spec.md',
            'data': base64.b64encode('# Spec\nAPI_VERSION = 2\n'.encode('utf-8')).decode(),
            'mime': 'text/markdown',
        })
        png_att = self.store.save({
            'name': 'ui.png',
            'data': base64.b64encode(TINY_PNG).decode(),
            'mime': 'image/png',
        })

        captured = {}

        class Transport:
            def generate(self, history, config, tools, instructions, on_delta, cancelled, set_upstream, purpose='tool_loop'):
                captured['history'] = history
                return make_response(text='spec.md(API_VERSION = 2)와 ui.png 이미지를 모두 확인했습니다.')

        self.manager.transport = Transport()
        u1, a1 = str(uuid4()), str(uuid4())
        chat = {
            'id': str(uuid4()),
            'title': '첨부 확인',
            'model': 'gpt-6.1-sol',
            'reasoning_effort': 'medium',
            'run_mode': 'act',
            'messages': [
                {
                    'id': u1,
                    'role': 'user',
                    'content': '이 두 파일 확인해 줘',
                    'attachments': [
                        {k: md_att[k] for k in ('id', 'name', 'size', 'mime', 'kind')},
                        {k: png_att[k] for k in ('id', 'name', 'size', 'mime', 'kind')},
                    ],
                    'status': 'complete',
                },
                {'id': a1, 'role': 'assistant', 'content': '', 'status': 'pending'},
            ],
        }
        chat, _ = self.server.vault.save(chat)
        run = self.manager.create({
            'chat_id': chat['id'],
            'answer_id': a1,
            'revision': chat['revision'],
            'project_id': project,
        })
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            cur = self.manager.store.get(run['id'])
            if cur['status'] in TERMINAL:
                break
            time.sleep(0.03)
        self.assertEqual(cur['status'], 'completed')

        # Stored user message stays crisp (NO raw file text dumped into content)
        stored_chat = self.server.vault.get(chat['id'])
        self.assertEqual(stored_chat['messages'][0]['content'], '이 두 파일 확인해 줘')
        self.assertEqual(len(stored_chat['messages'][0]['attachments']), 2)

        # Model received BOTH the markdown text AND the multimodal image!
        user_turns = [m for m in captured['history'] if m.get('role') == 'user']
        self.assertTrue(user_turns)
        parts = user_turns[-1]['content']
        self.assertIsInstance(parts, list)
        text_part = next(p['text'] for p in parts if p.get('type') == 'input_text')
        self.assertIn('이 두 파일 확인해 줘', text_part)
        self.assertIn('spec.md', text_part)
        self.assertIn('API_VERSION = 2', text_part)
        image_parts = [p for p in parts if p.get('type') == 'input_image']
        self.assertEqual(len(image_parts), 1)
        self.assertTrue(image_parts[0]['image_url'].startswith('data:image/png;base64,'))


if __name__ == '__main__':
    import unittest
    unittest.main()
