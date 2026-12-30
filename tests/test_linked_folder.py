"""Tests for Read-Only Linked Folder (server mount + zero-upload browser SSE bridge + agent tool integration)."""
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import threading
import time
from unittest import TestCase
from uuid import uuid4
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app import ChatServer
from agent.store import TERMINAL
from provider import APIError


def make_response(model='gpt-6.1-sol', name=None, args=None, text=''):
    ident = uuid4().hex
    calls = [{'type': 'function_call', 'name': name, 'call_id': ident, 'arguments': json.dumps(args, ensure_ascii=False)}] if name else []
    items = calls or [{'type': 'message', 'role': 'assistant', 'content': [{'type': 'output_text', 'text': text}]}]
    return {
        'id': ident,
        'items': items,
        'calls': calls,
        'text': text,
        'model': model,
        'usage': {'input_tokens': 10, 'output_tokens': 5, 'total_tokens': 15},
    }


class LinkedFolderTests(TestCase):
    def setUp(self):
        self.data_dir = self.enterContext(TemporaryDirectory())
        self.external_dir = self.enterContext(TemporaryDirectory())
        self.server = ChatServer(0, Path(self.data_dir))
        self.addCleanup(self.server.server_close)
        self.manager = self.server.agent
        self.router = self.manager.router
        self.router.organizer.set_enabled(False)
        self.lf = self.router.linked_folder

        # Build a nested directory tree in external_dir
        ext = Path(self.external_dir)
        (ext / 'README.md').write_text('# External Root\nHello linked world\n', encoding='utf-8')
        (ext / 'src' / 'core').mkdir(parents=True)
        (ext / 'src' / 'core' / 'engine.py').write_text(
            'def compute(x):\n    """Nested module."""\n    return x * 42\n',
            encoding='utf-8',
        )
        (ext / 'docs' / 'guides').mkdir(parents=True)
        (ext / 'docs' / 'guides' / 'setup.md').write_text('Step 1: connect folder\nStep 2: read subfolders\n', encoding='utf-8')
        (ext / 'assets').mkdir()
        (ext / 'assets' / 'logo.bin').write_bytes(b'\x89PNG\r\n\x1a\n\x00\x00binary')
        # Ignored / secret files that MUST NEVER be exposed
        (ext / '.env').write_text('OPENAI_API_KEY=sk-proj-secret12345678901234567890\n', encoding='utf-8')
        (ext / '.git').mkdir()
        (ext / '.git' / 'config').write_text('[core]\n', encoding='utf-8')
        (ext / 'node_modules' / 'pkg').mkdir(parents=True)
        (ext / 'node_modules' / 'pkg' / 'index.js').write_text('module.exports = 1;\n', encoding='utf-8')

    def test_server_mode_recursive_list_glob_search_read_and_security(self):
        # Forbid app data dir
        with self.assertRaises(APIError):
            self.lf.connect({'mode': 'server', 'root': self.data_dir})

        status = self.lf.connect({'mode': 'server', 'root': self.external_dir})
        self.assertTrue(status['connected'])
        self.assertEqual(status['mode'], 'server')

        # 1. Recursive list across all nested subfolders (skipping .env, .git, node_modules)
        listed = self.lf.execute('linked_folder_list', {'path': '.', 'cursor': None})
        paths = [f['path'] for f in listed['files']]
        self.assertIn('README.md', paths)
        self.assertIn('src/core/engine.py', paths)
        self.assertIn('docs/guides/setup.md', paths)
        self.assertNotIn('.env', paths)
        self.assertFalse(any(p.startswith('.git') or p.startswith('node_modules') for p in paths))

        # 2. Glob across nested subfolders
        globbed = self.lf.execute('linked_folder_glob', {'path': '.', 'glob': '**/*.py', 'limit': 50})
        self.assertEqual([f['path'] for f in globbed['files']], ['src/core/engine.py'])

        # 3. Regex search across nested subfolders
        searched = self.lf.execute('linked_folder_search', {
            'path': '.', 'glob': '**', 'pattern': 'return x \\* 42', 'context': 1, 'limit': 20,
        })
        self.assertEqual(len(searched['matches']), 1)
        self.assertEqual(searched['matches'][0]['path'], 'src/core/engine.py')
        self.assertEqual(searched['matches'][0]['line'], 3)
        self.assertTrue(len(searched['matches'][0]['context']) >= 2)

        # 4. Read nested file with pagination + binary handling
        read_py = self.lf.execute('linked_folder_read', {'path': 'src/core/engine.py', 'offset': 2, 'limit': 2})
        self.assertEqual(read_py['offset'], 2)
        self.assertEqual(read_py['total_lines'], 3)
        self.assertIn('return x * 42', read_py['content'])

        read_bin = self.lf.execute('linked_folder_read', {'path': 'assets/logo.bin', 'offset': 1, 'limit': 10})
        self.assertTrue(read_bin['binary'])

        # 5. Security blocks: secret files and path traversal
        with self.assertRaises(APIError):
            self.lf.execute('linked_folder_read', {'path': '.env', 'offset': 1, 'limit': 10})
        with self.assertRaises(APIError):
            self.lf.execute('linked_folder_read', {'path': '../etc/passwd', 'offset': 1, 'limit': 10})
        with self.assertRaises(APIError):
            self.lf.execute('linked_folder_read', {'path': '.git/config', 'offset': 1, 'limit': 10})

        # Disconnect cleanly
        off = self.lf.disconnect()
        self.assertFalse(off['connected'])

    def test_browser_bridge_on_demand_read_and_stale_tab_isolation(self):
        session_id = str(uuid4())
        st = self.lf.connect({'mode': 'browser', 'session_id': session_id, 'name': 'MyMacFolder'})
        self.assertTrue(st['connected'])
        self.assertEqual(st['mode'], 'browser')
        self.assertEqual(st['name'], 'MyMacFolder')

        # Background thread acting as the browser SSE bridge handler
        stop_evt = threading.Event()
        seen_ops = []

        def fake_browser():
            while not stop_evt.is_set():
                items, alive = self.lf.poll_requests(session_id, 0.05)
                if not alive:
                    return
                for req in items or []:
                    seen_ops.append(req['op'])
                    if req['op'] == 'list':
                        self.lf.respond({
                            'session_id': session_id,
                            'req_id': req['req_id'],
                            'ok': True,
                            'result': {
                                'folder': 'MyMacFolder',
                                'files': [
                                    {'path': 'nested/sub/note.txt', 'type': 'file', 'size': 42},
                                ],
                                'truncated': False,
                                'next_cursor': None,
                            },
                        })
                    elif req['op'] == 'read':
                        self.lf.respond({
                            'session_id': session_id,
                            'req_id': req['req_id'],
                            'ok': True,
                            'result': {
                                'folder': 'MyMacFolder',
                                'path': req['args']['path'],
                                'content': 'Live local file with token sk-proj-abcdefghijklmnopqrstuvwxyz1234',
                                'offset': 1,
                                'end_line': 1,
                                'total_lines': 1,
                                'bytes': 60,
                                'truncated': False,
                            },
                        })

        t = threading.Thread(target=fake_browser, daemon=True)
        t.start()
        try:
            listed = self.lf.execute('linked_folder_list', {'path': '.', 'cursor': None})
            self.assertEqual(listed['files'][0]['path'], 'nested/sub/note.txt')

            read = self.lf.execute('linked_folder_read', {'path': 'nested/sub/note.txt', 'offset': 1, 'limit': 20})
            self.assertIn('[REDACTED_API_KEY]', read['content'])
            self.assertNotIn('sk-proj-abcdef', read['content'])
            self.assertEqual(seen_ops, ['list', 'read'])

            # Stale session disconnect must NOT kill current session
            self.lf.disconnect({'session_id': 'some-old-tab-id'})
            self.assertTrue(self.lf.is_available())
        finally:
            stop_evt.set()
            self.lf.disconnect({'session_id': session_id})
            t.join(2)
        self.assertFalse(self.lf.is_available())

    def test_agent_run_receives_linked_folder_tools_in_plan_and_act_modes(self):
        project = self.router.projects.create('Main Workspace')['id']

        # When disconnected, linked_folder_* tools must NOT be offered
        dummy_run = {'id': 'r0', 'project_id': project, 'config': {'model': 'gpt-6.1-sol', 'mode': 'act', 'prompt': 'hi'}}
        names_off = {t['name'] for t in self.router.schemas(dummy_run) if 'name' in t}
        self.assertNotIn('linked_folder_read', names_off)

        # Connect external folder read-only and verify tools appear in BOTH plan & act modes
        self.lf.connect({'mode': 'server', 'root': self.external_dir})
        plan_run = {'id': 'r1', 'project_id': project, 'config': {'model': 'gpt-6.1-sol', 'mode': 'plan', 'prompt': 'inspect'}}
        names_plan = {t['name'] for t in self.router.schemas(plan_run) if 'name' in t}
        self.assertIn('linked_folder_list', names_plan)
        self.assertIn('linked_folder_read', names_plan)

        # End-to-end RunManager execution reading nested subfolder file from connected folder
        outer = self
        captured_tool_output = {}

        class Transport:
            def __init__(self):
                self.calls = 0

            def generate(self, history, config, tools, instructions, on_delta, cancelled, set_upstream, purpose='tool_loop'):
                self.calls += 1
                if self.calls == 1:
                    outer.assertIn('Connected Read-Only Folder:', '\n'.join(str(m.get('content', '')) for m in history))
                    return make_response(name='linked_folder_read', args={'path': 'src/core/engine.py', 'offset': 1, 'limit': 20})
                for item in history:
                    if item.get('type') == 'function_call_output':
                        captured_tool_output['raw'] = item['output']
                return make_response(text='연결된 폴더의 src/core/engine.py를 확인했습니다: x * 42를 반환합니다.')

        self.manager.transport = Transport()
        user_id, answer_id = str(uuid4()), str(uuid4())
        chat = {
            'id': str(uuid4()),
            'title': '연결 폴더 읽기 테스트',
            'model': 'gpt-6.1-sol',
            'reasoning_effort': 'medium',
            'run_mode': 'plan',
            'messages': [
                {'id': user_id, 'role': 'user', 'content': '연결된 폴더의 engine.py를 읽어 줘', 'status': 'complete'},
                {'id': answer_id, 'role': 'assistant', 'content': '', 'status': 'pending'},
            ],
        }
        chat, _ = self.server.vault.save(chat)
        run = self.manager.create({
            'chat_id': chat['id'],
            'answer_id': answer_id,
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
        self.assertIn('return x * 42', captured_tool_output.get('raw', ''))


if __name__ == '__main__':
    import unittest
    unittest.main()
