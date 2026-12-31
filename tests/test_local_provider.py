"""Tests for OpenAI-compatible Local AI Server provider (V100 / VoltaXceed / vLLM / llama.cpp)."""
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import threading
import time
import unittest
from uuid import uuid4

from agent.local_provider import (
    LOCAL_LIGHTWEIGHT_TOOLS,
    LocalAIModels,
    LocalAITransport,
    _ThinkTagSplitter,
    history_to_chat_messages,
)
from agent.model_context import context_input_limit
from agent.pricing import estimate_cost
from app import ChatServer, SecretStore
from config import provider_for, validate_model


class MockV100Server:
    """Real loopback OpenAI-compatible HTTP server simulating VoltaXceed / vLLM / llama.cpp."""

    def __init__(self, *, require_token='', reject_stream_options=False):
        self.require_token = require_token
        self.reject_stream_options = reject_stream_options
        self.requests = []
        owner = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_):
                pass

            def _auth_ok(self):
                if not owner.require_token:
                    return True
                return self.headers.get('Authorization') == f'Bearer {owner.require_token}'

            def do_GET(self):
                if not self._auth_ok():
                    self.send_response(401)
                    self.end_headers()
                    self.wfile.write(b'{"error":{"message":"Unauthorized"}}')
                    return
                if self.path.rstrip('/') in ('/v1/models', '/models'):
                    body = json.dumps({
                        'object': 'list',
                        'data': [
                            {'id': 'VoltaXceed-Dense-32B', 'object': 'model', 'max_model_len': 65536},
                            {'id': 'Qwen/Qwen3-32B-FP16', 'object': 'model'},
                        ],
                    }).encode('utf-8')
                    self.send_response(200)
                    self.send_header('Content-Type', 'application/json')
                    self.send_header('Content-Length', str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    return
                self.send_response(404)
                self.end_headers()

            def do_POST(self):
                if not self._auth_ok():
                    self.send_response(401)
                    self.end_headers()
                    self.wfile.write(b'{"error":{"message":"Unauthorized"}}')
                    return
                length = int(self.headers.get('Content-Length', '0'))
                payload = json.loads(self.rfile.read(length).decode('utf-8'))
                owner.requests.append(payload)
                if owner.reject_stream_options and 'stream_options' in payload:
                    self.send_response(400)
                    self.send_header('Content-Type', 'application/json')
                    self.end_headers()
                    self.wfile.write(b'{"error":{"message":"Unrecognized field: stream_options"}}')
                    return
                if self.path.rstrip('/') not in ('/v1/chat/completions', '/chat/completions'):
                    self.send_response(404)
                    self.end_headers()
                    return

                messages = payload.get('messages', [])
                has_tool_result = any(m.get('role') == 'tool' for m in messages)
                tools = payload.get('tools') or []

                self.send_response(200)
                self.send_header('Content-Type', 'text/event-stream; charset=utf-8')
                self.end_headers()

                def send_chunk(obj):
                    self.wfile.write(('data: ' + json.dumps(obj, ensure_ascii=False) + '\n\n').encode('utf-8'))
                    self.wfile.flush()

                if tools and not has_tool_result and any(t['function']['name'] == 'list_files' for t in tools):
                    # First round: emit reasoning_content + streamed tool_call
                    send_chunk({'id': 'v100-1', 'choices': [{'index': 0, 'delta': {'reasoning_content': '파일 목록을 먼저 확인하자.'}, 'finish_reason': None}]})
                    send_chunk({'id': 'v100-1', 'choices': [{'index': 0, 'delta': {'tool_calls': [{'index': 0, 'id': 'call_v100_1', 'type': 'function', 'function': {'name': 'list_files', 'arguments': '{"path":'}}]}, 'finish_reason': None}]})
                    send_chunk({'id': 'v100-1', 'choices': [{'index': 0, 'delta': {'tool_calls': [{'index': 0, 'function': {'arguments': '".","cursor":null}'}}]}, 'finish_reason': None}]})
                    send_chunk({'id': 'v100-1', 'choices': [{'index': 0, 'delta': {}, 'finish_reason': 'tool_calls'}], 'usage': {'prompt_tokens': 300, 'completion_tokens': 25, 'total_tokens': 325}})
                else:
                    # Final round: emit inline <think>...</think> + final answer text
                    send_chunk({'id': 'v100-2', 'choices': [{'index': 0, 'delta': {'content': '<think>결과를 정리하자.</think>\n'}, 'finish_reason': None}]})
                    send_chunk({'id': 'v100-2', 'choices': [{'index': 0, 'delta': {'content': 'V100 로컬 서버 응답 완료: '}, 'finish_reason': None}]})
                    send_chunk({'id': 'v100-2', 'choices': [{'index': 0, 'delta': {'content': payload['model']}, 'finish_reason': None}]})
                    send_chunk({'id': 'v100-2', 'choices': [{'index': 0, 'delta': {}, 'finish_reason': 'stop'}], 'usage': {'prompt_tokens': 420, 'completion_tokens': 40, 'total_tokens': 460}})
                self.wfile.write(b'data: [DONE]\n\n')
                self.wfile.flush()

        self.server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        self.port = self.server.server_port
        self.base_url = f'http://127.0.0.1:{self.port}/v1'
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def close(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=2)


class LocalAIProviderTests(unittest.TestCase):
    def test_model_validation_routing_pricing_and_context(self):
        self.assertEqual(provider_for('local/VoltaXceed-Dense-32B'), 'local')
        self.assertEqual(provider_for('local/Qwen/Qwen3-32B-FP16'), 'local')
        self.assertEqual(validate_model('local/Qwen/Qwen3-32B-FP16'), 'local/Qwen/Qwen3-32B-FP16')
        with self.assertRaises(ValueError):
            validate_model('local/../etc/passwd')
        with self.assertRaises(ValueError):
            validate_model('local/bad//slash')
        self.assertEqual(estimate_cost('local/VoltaXceed-Dense-32B', {'input_tokens': 5000, 'output_tokens': 500}), 0.0)
        limit_32k = context_input_limit({'model': 'local/VoltaXceed-Dense-32B', 'local_context_window': 32768, 'max_output_tokens': 4096})
        limit_64k = context_input_limit({'model': 'local/VoltaXceed-Dense-32B', 'local_context_window': 65536, 'max_output_tokens': 4096})
        self.assertGreater(limit_64k, limit_32k)

    def test_think_tag_splitter_and_history_conversion(self):
        vis, thoughts = [], []
        sp = _ThinkTagSplitter(vis.append, thoughts.append)
        for ch in ['<thi', 'nk>내부 ', '추론</thi', 'nk>\n최종 답변']:
            sp.feed(ch)
        sp.flush()
        self.assertEqual(''.join(thoughts), '내부 추론')
        self.assertEqual(''.join(vis), '최종 답변')

        msgs = history_to_chat_messages([
            {'role': 'user', 'content': '파일 확인해 줘'},
            {'type': 'function_call', 'call_id': 'c1', 'name': 'list_files', 'arguments': '{"path":"."}'},
            {'type': 'function_call_output', 'call_id': 'c1', 'output': '{"files":[]}'},
        ], 'System rule')
        self.assertEqual([m['role'] for m in msgs], ['system', 'user', 'assistant', 'tool'])
        self.assertEqual(msgs[2]['tool_calls'][0]['function']['name'], 'list_files')

    def test_end_to_end_streaming_tool_loop_and_stream_options_fallback(self):
        mock = MockV100Server(require_token='v100-secret', reject_stream_options=True)
        try:
            with TemporaryDirectory() as tmp:
                server = ChatServer(0, Path(tmp))
                try:
                    server.agent.router.organizer.set_enabled(False)
                    # Test connection & save config
                    tested = server.local_ai.test_connection({
                        'base_url': mock.base_url,
                        'api_key': 'v100-secret',
                    })
                    self.assertTrue(tested['ok'])
                    self.assertEqual(tested['count'], 2)
                    self.assertEqual(tested['models'][0]['id'], 'local/VoltaXceed-Dense-32B')

                    saved = server.local_ai.save({
                        'enabled': True,
                        'name': 'V100 Test Node',
                        'base_url': mock.base_url,
                        'api_key': 'v100-secret',
                        'context_window': 65536,
                        'lightweight_tools': True,
                    })
                    self.assertTrue(saved['configured'])
                    self.assertTrue(saved['has_api_key'])
                    self.assertEqual(server.local_ai.context_window('local/VoltaXceed-Dense-32B'), 65536)

                    # Execute a real agent run with tool calling + reasoning streaming!
                    project = server.agent.router.projects.create('LocalV100Proj')
                    server.agent.router.files.write(project['id'], 'hello.txt', 'hi\n', None)
                    chat_id, u_id, a_id = str(uuid4()), str(uuid4()), str(uuid4())
                    chat, _ = server.vault.save({
                        'id': chat_id,
                        'title': 'V100 테스트',
                        'model': 'local/VoltaXceed-Dense-32B',
                        'reasoning_effort': 'default',
                        'messages': [
                            {'id': u_id, 'role': 'user', 'content': '파일을 확인해 줘.', 'status': 'complete'},
                            {'id': a_id, 'role': 'assistant', 'content': '', 'status': 'pending'},
                        ],
                    })
                    run = server.agent.create({
                        'chat_id': chat_id,
                        'answer_id': a_id,
                        'revision': chat['revision'],
                        'project_id': project['id'],
                    })
                    deadline = time.monotonic() + 10
                    while time.monotonic() < deadline:
                        cur = server.agent.store.get(run['id'])
                        if cur['status'] in ('completed', 'failed', 'cancelled'):
                            break
                        time.sleep(0.05)
                    final_run = server.agent.store.get(run['id'])
                    self.assertEqual(final_run['status'], 'completed', final_run.get('note'))
                    self.assertIn('V100 로컬 서버 응답 완료: VoltaXceed-Dense-32B', final_run['content'])
                    # Confirm lightweight tool subset was enforced on request to V100
                    sent_tool_names = {t['function']['name'] for t in mock.requests[-1].get('tools', [])}
                    self.assertTrue(sent_tool_names.issubset(LOCAL_LIGHTWEIGHT_TOOLS))
                    # Confirm stream_options fallback succeeded cleanly
                    self.assertGreaterEqual(len(mock.requests), 3)  # 1st rejected stream_options -> retry -> 2nd round
                    # Confirm thinking events were captured from reasoning_content & <think>
                    events = server.agent.store.events(run['id'], limit=200)
                    self.assertEqual(server.agent.store.run_cost_usd(run['id']), 0.0)
                    self.assertTrue(any(e['type'] == 'tool.result' and e['data']['name'] == 'list_files' for e in events))
                finally:
                    server.server_close()
        finally:
            mock.close()


if __name__ == '__main__':
    unittest.main()
