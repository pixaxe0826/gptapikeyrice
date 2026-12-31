"""Comprehensive tests for harness upgrades 1-12."""
import base64
import io
import json
import os
from pathlib import Path
import struct
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch
from urllib.error import HTTPError
from uuid import uuid4
import zipfile

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from account import UsageLedger
from agent.anthropic import ClaudeTransport, thinking_config
from agent.context import context_size, item_size
from agent.pricing import estimate_cost
from agent.replay import model_result
from agent.runner import _message_hash
from agent.store import TERMINAL
from agent.transport import Cancelled, ResponsesTransport
from app import ChatServer
from config import supports_tool_search
from provider import APIError


MODEL_INFO = {
    'id': 'claude-fable-5-2',
    'max_tokens': 32768,
    'capabilities': {
        'thinking': {'types': {'adaptive': {'supported': True}, 'enabled': {'supported': True}}},
        'effort': {'low': {'supported': True}, 'high': {'supported': True}, 'xhigh': {'supported': True}},
    },
}


def claude_stream(blocks, stop='end_turn', response_id='msg_1', model='claude-fable-5-2'):
    events = [{'type': 'message_start', 'message': {'id': response_id, 'model': model,
               'usage': {'input_tokens': 1000, 'cache_read_input_tokens': 500}}}]
    for i, block in enumerate(blocks):
        start = dict(block)
        deltas = []
        for field, kind in [('text', 'text_delta'), ('thinking', 'thinking_delta'), ('signature', 'signature_delta')]:
            if field in start:
                deltas.append({'type': kind, field: start[field]})
                start[field] = ''
        if block['type'] == 'tool_use':
            raw = json.dumps(start['input'])
            start['input'] = {}
            deltas.append({'type': 'input_json_delta', 'partial_json': raw})
        events.append({'type': 'content_block_start', 'index': i, 'content_block': start})
        events.extend({'type': 'content_block_delta', 'index': i, 'delta': d} for d in deltas)
        events.append({'type': 'content_block_stop', 'index': i})
    events.extend([
        {'type': 'message_delta', 'delta': {'stop_reason': stop}, 'usage': {'output_tokens': 100}},
        {'type': 'message_stop'},
    ])
    return io.BytesIO(''.join('data: ' + json.dumps(e) + '\n\n' for e in events).encode())


def make_jpeg(width=1280, height=900, pad=180000):
    # Minimal valid SOI + APP0 + SOF0 + EOI JPEG binary
    app0 = b'\xff\xe0\x00\x10JFIF\x00\x01\x01\x00\x00\x01\x00\x01\x00\x00'
    sof0 = b'\xff\xc0\x00\x0b\x08' + struct.pack('>HH', height, width) + b'\x01\x01\x11\x00'
    return b'\xff\xd8' + app0 + sof0 + (b'\x00' * pad) + b'\xff\xd9'


def make_gif(width=800, height=600, pad=160000):
    return b'GIF89a' + struct.pack('<HH', width, height) + (b'\x00' * pad)


def make_webp_vp8x(width=1024, height=768, pad=160000):
    w = (width - 1).to_bytes(3, 'little')
    h = (height - 1).to_bytes(3, 'little')
    header = b'RIFF' + struct.pack('<I', 22 + pad) + b'WEBP' + b'VP8X' + struct.pack('<I', 10) + b'\x00\x00\x00\x00' + w + h
    return header + (b'\x00' * pad)


def make_minimal_docx(path, text):
    xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
        f'<w:body><w:p><w:r><w:t>{text}</w:t></w:r></w:p></w:body></w:document>'
    )
    with zipfile.ZipFile(path, 'w') as zf:
        zf.writestr('[Content_Types].xml', '<?xml version="1.0" encoding="UTF-8"?><Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types"><Default Extension="xml" ContentType="application/xml"/></Types>')
        zf.writestr('word/document.xml', xml)


class HarnessUpgradeTests(unittest.TestCase):
    # Item 1: supports_tool_search for claude-fable and claude-mythos
    def test_1_supports_tool_search_includes_fable_and_mythos(self):
        for model in ('claude-fable-5', 'claude-fable-5-2', 'claude-mythos-5', 'claude-mythos-preview',
                      'claude-opus-4-5', 'claude-sonnet-5-5', 'gpt-6.1-sol'):
            with self.subTest(model=model):
                self.assertTrue(supports_tool_search(model))
        for legacy in ('claude-sonnet-4-0', 'claude-haiku-3-5', 'gpt-4o', 'unknown-model'):
            with self.subTest(model=legacy):
                self.assertFalse(supports_tool_search(legacy))

    # Item 2: Transient API retry with backoff for Claude & OpenAI
    def test_2_anthropic_and_openai_transient_retry(self):
        from types import SimpleNamespace
        ct = ClaudeTransport(SimpleNamespace(key=lambda: 'sk-ant-test', details=lambda _: MODEL_INFO))
        err_529 = HTTPError('https://api.anthropic.com/v1/messages', 529, 'Overloaded', {'Retry-After': '0.01'}, io.BytesIO(b'{}'))
        err_429 = HTTPError('https://api.anthropic.com/v1/messages', 429, 'Rate Limit', {}, io.BytesIO(b'{}'))
        retries = []
        with patch('agent.anthropic.RETRY_BACKOFFS', (0.01, 0.01, 0.01)), \
             patch('agent.anthropic.request.build_opener') as opener:
            opener.return_value.open.side_effect = [err_529, err_429, claude_stream([{'type': 'text', 'text': 'recovered'}])]
            res = ct.generate(
                [{'role': 'user', 'content': 'hi'}],
                {'model': 'claude-fable-5-2', 'reasoning_effort': 'high', 'max_output_tokens': 2000},
                [], 'sys', lambda _: None, lambda: False, lambda _: None,
                on_retry=lambda a, t, d, e: retries.append((a, t, getattr(e, 'upstream_status', e.status))),
            )
        self.assertEqual(res['text'], 'recovered')
        self.assertEqual([(a, s) for a, _, s in retries], [(1, 529), (2, 429)])

        # OpenAI ResponsesTransport retry on 503
        rt = ResponsesTransport(SimpleNamespace(load=lambda: 'sk-openai-test'))
        err_503 = HTTPError('https://api.openai.com/v1/responses', 503, 'Unavailable', {}, io.BytesIO(b'{}'))
        ok_body = json.dumps({
            'id': 'resp_ok', 'status': 'completed', 'model': 'gpt-6.1-sol',
            'output': [{'type': 'message', 'role': 'assistant', 'content': [{'type': 'output_text', 'text': 'ok'}]}],
            'usage': {'input_tokens': 10, 'output_tokens': 5, 'total_tokens': 15},
        }).encode()
        class FakeResp(io.BytesIO):
            headers = {'Content-Type': 'application/json'}
        o_retries = []
        with patch('agent.transport.RETRY_BACKOFFS', (0.01, 0.01)), \
             patch('agent.transport.request.build_opener') as opener:
            opener.return_value.open.side_effect = [err_503, FakeResp(ok_body)]
            res2 = rt.generate(
                [{'role': 'user', 'content': 'hi'}],
                {'model': 'gpt-6.1-sol', 'reasoning_effort': 'high', 'max_output_tokens': 2000},
                [], 'sys', lambda _: None, lambda: False, lambda _: None,
                on_retry=lambda a, t, d, e: o_retries.append(a),
            )
        self.assertEqual(res2['text'], 'ok')
        self.assertEqual(o_retries, [1])

    # Item 3: resume() visible_hashes matches create()
    def test_3_resume_visible_hashes_preserves_history(self):
        with tempfile.TemporaryDirectory() as tmp:
            server = ChatServer(0, Path(tmp) / 'data')
            try:
                server.agent.router.organizer.set_enabled(False)
                seen_histories = []
                call_n = [0]
                def fake_gen(history, config, tools, instructions, on_delta, cancelled, set_upstream, purpose='tool_loop'):
                    call_n[0] += 1
                    seen_histories.append(list(history))
                    if call_n[0] == 1:
                        raise APIError('simulated failure', 502)
                    return {
                        'id': f'resp_{call_n[0]}', 'model': config['model'], 'text': f'reply-{call_n[0]}',
                        'calls': [], 'usage': {'input_tokens': 10, 'output_tokens': 5, 'total_tokens': 15},
                        'items': [{'type': 'message', 'role': 'assistant', 'content': [{'type': 'output_text', 'text': f'reply-{call_n[0]}'}]}],
                    }
                server.agent.transport = type('T', (), {'generate': staticmethod(fake_gen)})()
                proj = server.agent.router.projects.create('ResumeHash')
                r1 = server.agent.create_headless({'project': proj['id'], 'model': 'gpt-6.1-sol', 'prompt': 'turn 1'})
                deadline = time.monotonic() + 5
                while (server.agent.store.get(r1['id'])['status'] not in TERMINAL or r1['chat_id'] in server.active_chats) and time.monotonic() < deadline:
                    time.sleep(0.02)
                self.assertEqual(server.agent.store.get(r1['id'])['status'], 'failed')

                chat = server.vault.get(r1['chat_id'])
                r2 = server.agent.resume(r1['id'], {'revision': chat['revision'], 'request_id': str(uuid4())})
                deadline = time.monotonic() + 5
                while (server.agent.store.get(r2['id'])['status'] not in TERMINAL or r1['chat_id'] in server.active_chats) and time.monotonic() < deadline:
                    time.sleep(0.02)
                self.assertEqual(server.agent.store.get(r2['id'])['status'], 'completed')

                # Next turn in same chat MUST match visible_hashes and reuse previous run's history
                r2_full = server.agent.store.get(r2['id'])
                chat_after = server.vault.get(r1['chat_id'])
                expected_hashes = [_message_hash(m) for m in chat_after['messages'][:-1]]
                self.assertEqual(r2_full['config']['visible_hashes'], expected_hashes)

                r3 = server.agent.create_headless({'project': proj['id'], 'model': 'gpt-6.1-sol', 'prompt': 'turn 3'}, client_session=r1['chat_id'])
                deadline = time.monotonic() + 5
                while server.agent.store.get(r3['id'])['status'] not in TERMINAL and time.monotonic() < deadline:
                    time.sleep(0.02)
                self.assertEqual(server.agent.store.get(r3['id'])['status'], 'completed')
                # Turn 3 history carries forward the Responses-shaped output_text item from turn 2!
                self.assertTrue(any(item.get('type') == 'message' for item in seen_histories[-1]))
            finally:
                server.server_close()

    # Item 4: JPEG, GIF, WebP image dimension sizing in agent/context.py
    def test_4_image_context_size_for_jpeg_gif_webp(self):
        for mime, raw in (
            ('image/jpeg', make_jpeg(1280, 900)),
            ('image/gif', make_gif(800, 600)),
            ('image/webp', make_webp_vp8x(1024, 768)),
        ):
            with self.subTest(mime=mime):
                url = f'data:{mime};base64,' + base64.b64encode(raw).decode()
                item = {'role': 'user', 'content': [{'type': 'input_image', 'image_url': url}]}
                self.assertGreater(len(url), 200_000)
                self.assertLess(item_size(item), 60_000)
        # Invalid JPEG must NOT bypass budget
        bad = {'role': 'user', 'content': [{'type': 'input_image', 'image_url': 'data:image/jpeg;base64,' + 'A' * 60000}]}
        self.assertGreater(item_size(bad), 60000)

    # Item 6: Non-persistent live steer (queue + cancel + interrupt)
    def test_6_general_run_live_steer_and_cancel(self):
        with tempfile.TemporaryDirectory() as tmp:
            server = ChatServer(0, Path(tmp) / 'data')
            try:
                server.agent.router.organizer.set_enabled(False)
                step1_started = threading.Event()
                step1_release = threading.Event()
                seen_prompts = []
                call_n = [0]
                def fake_gen(history, config, tools, instructions, on_delta, cancelled, set_upstream, purpose='tool_loop'):
                    call_n[0] += 1
                    seen_prompts.append(history[-1]['content'] if isinstance(history[-1].get('content'), str) else '')
                    if call_n[0] == 1:
                        step1_started.set()
                        step1_release.wait(5)
                        return {
                            'id': 'r1', 'model': config['model'], 'text': 'step 1',
                            'calls': [{'type': 'function_call', 'call_id': 'c1', 'name': 'list_files', 'arguments': '{"path":".","cursor":null}'}],
                            'usage': {'input_tokens': 100, 'output_tokens': 20, 'total_tokens': 120},
                            'items': [{'type': 'function_call', 'call_id': 'c1', 'name': 'list_files', 'arguments': '{"path":".","cursor":null}'}],
                        }
                    return {
                        'id': 'r2', 'model': config['model'], 'text': 'steered ok', 'calls': [],
                        'usage': {'input_tokens': 100, 'output_tokens': 20, 'total_tokens': 120},
                        'items': [{'type': 'message', 'role': 'assistant', 'content': [{'type': 'output_text', 'text': 'steered ok'}]}],
                    }
                server.agent.transport = type('T', (), {'generate': staticmethod(fake_gen)})()
                proj = server.agent.router.projects.create('LiveSteer')
                run = server.agent.create_headless({'project': proj['id'], 'model': 'gpt-6.1-sol', 'prompt': 'do work'})
                self.assertTrue(step1_started.wait(5))

                # Queue two steers, cancel the first, keep the second
                s1 = server.agent.steer_run(run['id'], {'message': 'drop this'})
                s2 = server.agent.steer_run(run['id'], {'message': 'focus on unit tests'})
                server.agent.cancel_run_steer(run['id'], {'steer_id': s1['steer']['id']})
                self.assertEqual([x['id'] for x in server.agent.pending_run_steers(run['id'])], [s2['steer']['id']])

                step1_release.set()
                deadline = time.monotonic() + 5
                while server.agent.store.get(run['id'])['status'] not in TERMINAL and time.monotonic() < deadline:
                    time.sleep(0.02)
                self.assertEqual(server.agent.store.get(run['id'])['status'], 'completed')
                self.assertIn('focus on unit tests', seen_prompts[1])
                self.assertNotIn('drop this', seen_prompts[1])
            finally:
                server.server_close()

    # Item 8: Cost estimation, persistent usage purposes, and max_cost_usd cap
    def test_8_pricing_usage_purposes_and_cost_budget_cap(self):
        # Claude Fable pricing: 100k total input = 80k cache read ($1.5/M = 0.12) + 10k cache write ($18.75/M = 0.1875) + 10k uncached ($15/M = 0.15) + 10k out ($75/M = 0.75) = $1.2075
        usd = estimate_cost('claude-fable-5-2', {
            'input_tokens': 100_000, 'cache_read_input_tokens': 80_000,
            'cache_creation_input_tokens': 10_000, 'output_tokens': 10_000,
        })
        self.assertAlmostEqual(usd, 1.2075, places=4)

        with tempfile.TemporaryDirectory() as tmp:
            ledger = UsageLedger(Path(tmp))
            ledger.record('id-1', 'claude-fable-5-2', {'input_tokens': 1000, 'output_tokens': 200, 'total_tokens': 1200}, 'persistent_eval')
            summary = ledger.summary('current')
            self.assertGreater(summary['estimated_usd'], 0)
            self.assertEqual([p['purpose'] for p in summary['by_purpose']], ['persistent_eval'])

            # Test max_cost_usd budget cap pauses run cleanly
            server = ChatServer(0, Path(tmp) / 'data')
            try:
                server.agent.router.organizer.set_enabled(False)
                proj = server.agent.router.projects.create('CostCap')
                server.agent.router.projects.configure(proj['id'], {'max_cost_usd': 0.50})
                call_n = [0]
                def expensive_gen(history, config, tools, instructions, on_delta, cancelled, set_upstream, purpose='tool_loop'):
                    call_n[0] += 1
                    return {
                        'id': f'exp_{call_n[0]}', 'model': 'claude-fable-5-2', 'text': 'working',
                        'calls': [{'type': 'function_call', 'call_id': f'c{call_n[0]}', 'name': 'list_files', 'arguments': '{"path":".","cursor":null}'}],
                        'usage': {'input_tokens': 100_000, 'output_tokens': 10_000, 'total_tokens': 110_000},
                        'items': [{'type': 'function_call', 'call_id': f'c{call_n[0]}', 'name': 'list_files', 'arguments': '{"path":".","cursor":null}'}],
                    }
                server.agent.transport = type('T', (), {'generate': staticmethod(expensive_gen)})()
                run = server.agent.create_headless({'project': proj['id'], 'model': 'claude-fable-5-2', 'prompt': 'big job'})
                deadline = time.monotonic() + 5
                while server.agent.store.get(run['id'])['status'] not in TERMINAL and time.monotonic() < deadline:
                    time.sleep(0.02)
                final = server.agent.store.get(run['id'])
                self.assertEqual(final['status'], 'budget_exhausted')
                self.assertIn('0.50', final['note'])
                self.assertEqual(call_n[0], 1)
            finally:
                server.server_close()

    # Item 9: show_thinking config + thinking_delta + live_snapshot
    def test_9_show_thinking_and_live_snapshot(self):
        self.assertEqual(thinking_config(MODEL_INFO, 'high', 8192, show_thinking=False)['thinking']['display'], 'omitted')
        self.assertEqual(thinking_config(MODEL_INFO, 'high', 8192, show_thinking=True)['thinking']['display'], 'summarized')
        with tempfile.TemporaryDirectory() as tmp:
            server = ChatServer(0, Path(tmp) / 'data')
            try:
                saved = server.settings.save({'show_thinking': True})
                self.assertTrue(saved['show_thinking'])
                server.agent.router.organizer.set_enabled(False)
                server.claude.key = lambda: 'sk-ant-test'
                server.claude.details = lambda _: MODEL_INFO
                proj = server.agent.router.projects.create('ThinkingTest')
                with patch('agent.anthropic.open_request', return_value=claude_stream([
                    {'type': 'thinking', 'thinking': 'Step-by-step reasoning summary.', 'signature': 'sig1'},
                    {'type': 'text', 'text': 'Final answer'},
                ])):
                    run = server.agent.create_headless({'project': proj['id'], 'model': 'claude-fable-5-2', 'prompt': 'think', 'reasoning_effort': 'high'})
                    deadline = time.monotonic() + 5
                    while server.agent.store.get(run['id'])['status'] not in TERMINAL and time.monotonic() < deadline:
                        time.sleep(0.02)
                events = server.agent.store.events(run['id'], limit=100)
                thinking_evs = [e for e in events if e['type'] == 'thinking.delta']
                self.assertTrue(any('Step-by-step' in e['data']['text'] for e in thinking_evs))
                snap = server.agent.live_snapshot(run['id'])
                self.assertEqual(snap['status'], 'completed')
                self.assertGreater(snap['usage']['estimated_usd'], 0)
            finally:
                server.server_close()

    # Item 11: Linked folder per-project binding + image & document reading
    def test_11_linked_folder_project_scope_and_rich_reads(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            server = ChatServer(0, root / 'data')
            try:
                folder_a = root / 'folder_a'
                folder_b = root / 'folder_b'
                folder_a.mkdir(); folder_b.mkdir()
                (folder_a / 'note.txt').write_text('from A', encoding='utf-8')
                (folder_b / 'note.txt').write_text('from B', encoding='utf-8')
                (folder_b / 'pic.png').write_bytes(b'\x89PNG\r\n\x1a\n' + b'\0\0\0\rIHDR' + struct.pack('>II', 16, 16) + b'\x08\x02\0\0\0')
                make_minimal_docx(folder_b / 'report.docx', 'Quantum Circuit Spec 42')

                p1 = server.agent.router.projects.create('P1')
                p2 = server.agent.router.projects.create('P2')
                lf = server.agent.router.linked_folder
                lf.connect({'mode': 'server', 'root': str(folder_a)})
                lf.connect({'mode': 'server', 'root': str(folder_b), 'project_id': p2['id']})

                # p1 falls back to global folder_a, p2 uses its own bound folder_b
                self.assertEqual(lf.status(p1['id'])['name'], 'folder_a')
                self.assertEqual(lf.status(p2['id'])['name'], 'folder_b')
                self.assertEqual(lf.status(p2['id'])['scope'], 'project')

                r_a = lf.execute('linked_folder_read', {'path': 'note.txt', 'offset': 1, 'limit': 10}, project_id=p1['id'])
                self.assertIn('from A', r_a['content'])

                r_img = lf.execute('linked_folder_read', {'path': 'pic.png', 'offset': 1, 'limit': 10}, project_id=p2['id'])
                self.assertEqual(r_img['kind'], 'image')
                self.assertTrue(r_img['image_data_url'].startswith('data:image/png;base64,'))
                projected = model_result('linked_folder_read', {'path': 'pic.png'}, r_img, 'c1')
                self.assertNotIn('image_data_url', projected)
                self.assertTrue(projected['image_attached'])

                r_doc = lf.execute('linked_folder_read', {'path': 'report.docx', 'offset': 1, 'limit': 10}, project_id=p2['id'])
                self.assertEqual(r_doc['kind'], 'document')
                self.assertIn('Quantum Circuit Spec 42', r_doc['content'])
            finally:
                server.server_close()

    # Item 12: Attachment delete + orphan GC
    def test_12_attachment_delete_and_orphan_gc(self):
        with tempfile.TemporaryDirectory() as tmp:
            server = ChatServer(0, Path(tmp) / 'data')
            try:
                att_store = server.agent.router.attachments
                kept = att_store.save({'name': 'keep.md', 'data': base64.b64encode(b'# keep').decode()})
                orphan = att_store.save({'name': 'orphan.md', 'data': base64.b64encode(b'# orphan').decode()})
                direct = att_store.save({'name': 'direct.md', 'data': base64.b64encode(b'# direct').decode()})

                # Direct delete removes immediately
                res = att_store.delete(direct['id'])
                self.assertTrue(res['deleted'])
                with self.assertRaises(APIError):
                    att_store.read_bytes(direct['id'])

                # Reference `kept` inside a saved chat
                chat = {
                    'id': str(uuid4()), 'title': 'Keep Att', 'revision': 0, 'shared': True, 'concepts': [],
                    'model': 'gpt-6.1-sol', 'reasoning_effort': 'default',
                    'messages': [{'id': str(uuid4()), 'role': 'user', 'content': 'check', 'status': 'complete', 'attachments': [kept]}],
                }
                server.vault.save(chat)

                # Backdate both kept and orphan to > 48h ago so GC considers them
                with server.agent.store.connect() as db:
                    db.execute("UPDATE chat_attachments SET created_at='2020-01-01T00:00:00+00:00'")
                removed = att_store.cleanup_orphans(server.vault, min_age_seconds=3600)
                self.assertEqual(removed, 1)
                self.assertEqual(att_store.read_bytes(kept['id'])[1], b'# keep')
                with self.assertRaises(APIError):
                    att_store.read_bytes(orphan['id'])
            finally:
                server.server_close()

    # Item 7: KaTeX vendor bundle + font Content-Type
    def test_7_katex_vendor_bundle_present_and_served(self):
        repo = Path(__file__).resolve().parents[1]
        self.assertTrue((repo / 'static/vendor/katex/katex.min.js').is_file())
        self.assertTrue((repo / 'static/vendor/katex/katex.min.css').is_file())
        self.assertTrue((repo / 'static/vendor/katex/fonts/KaTeX_Main-Regular.woff2').is_file())

    # QA Regression Tests
    def test_qa_transport_show_thinking_default_none_fallback_and_summary_done(self):
        from agent.transport import Cancelled, ResponsesTransport, collect_response
        sent_bodies = []

        class FakeKeyStore:
            def load(self):
                return 'sk-test'

        class FakeStream:
            def __init__(self, lines):
                self.headers = {'Content-Type': 'text/event-stream'}
                self._buf = io.BytesIO(b''.join(lines))
            def readline(self, size=-1):
                return self._buf.readline(size)
            def close(self):
                pass

        # 1. reasoning_effort='default' with show_thinking=True sends reasoning.summary='auto',
        #    and gracefully falls back on HTTP 400 mentioning summary/verified.
        calls = [0]
        def fake_open(req, timeout=180):
            calls[0] += 1
            body = json.loads(req.data.decode('utf-8'))
            sent_bodies.append(body)
            if calls[0] == 1:
                raise HTTPError(
                    req.full_url, 400, 'Bad Request', {},
                    io.BytesIO(b'{"error":{"message":"Your organization must be verified to generate reasoning summaries"}}'),
                )
            sse = [
                b'data: {"type":"response.output_text.delta","delta":"OK"}\n\n',
                b'data: {"type":"response.completed","response":{"id":"r1","status":"completed","model":"gpt-6.1-sol","output":[{"type":"message","content":[{"type":"output_text","text":"OK"}]}],"usage":{"input_tokens":10,"output_tokens":5,"total_tokens":15}}}\n\n',
            ]
            return FakeStream(sse)

        transport = ResponsesTransport(FakeKeyStore())
        with patch('agent.transport.request.build_opener') as build_opener:
            build_opener.return_value.open.side_effect = fake_open
            out = transport.generate(
                [{'role': 'user', 'content': 'hi'}],
                {'model': 'gpt-6.1-sol', 'reasoning_effort': 'default', 'max_output_tokens': 1024, 'show_thinking': True},
                [], 'sys', lambda t: None, lambda: False, lambda u: None,
            )
        self.assertEqual(out['text'], 'OK')
        self.assertEqual(len(sent_bodies), 2)
        self.assertEqual(sent_bodies[0].get('reasoning'), {'summary': 'auto'})
        self.assertNotIn('reasoning', sent_bodies[1])

        # 2. reasoning_effort='none' with show_thinking=True must NOT send summary='auto'
        sent_bodies.clear()
        with patch('agent.transport.request.build_opener') as build_opener:
            build_opener.return_value.open.side_effect = lambda req, timeout=180: (
                sent_bodies.append(json.loads(req.data.decode('utf-8'))),
                FakeStream([
                    b'data: {"type":"response.completed","response":{"id":"r2","status":"completed","model":"gpt-6.1-terra","output":[{"type":"message","content":[{"type":"output_text","text":"OK"}]}],"usage":{"input_tokens":10,"output_tokens":5,"total_tokens":15}}}\n\n',
                ]),
            )[1]
            transport.generate(
                [{'role': 'user', 'content': 'hi'}],
                {'model': 'gpt-6.1-terra', 'reasoning_effort': 'none', 'max_output_tokens': 1024, 'show_thinking': True},
                [], 'sys', lambda t: None, lambda: False, lambda u: None,
            )
        self.assertEqual(sent_bodies[0].get('reasoning'), {'effort': 'none'})

        # 3. collect_response extracts reasoning summary from output_item.done when no deltas were streamed
        thinking_chunks = []
        stream = FakeStream([
            b'data: {"type":"response.output_item.done","output_index":0,"item":{"type":"reasoning","summary":[{"type":"summary_text","text":"First check"},{"type":"summary_text","text":"Second check"}]}}\n\n',
            b'data: {"type":"response.completed","response":{"id":"r3","status":"completed","model":"gpt-6.1-sol","output":[{"type":"message","content":[{"type":"output_text","text":"Done"}]}],"usage":{"input_tokens":10,"output_tokens":5,"total_tokens":15}}}\n\n',
        ])
        collect_response(stream, lambda t: None, lambda: False, on_thinking=thinking_chunks.append)
        self.assertEqual(''.join(thinking_chunks), 'First check\n\nSecond check')

    def test_qa_checkpoints_listing_unsaved_uuid_returns_empty_and_invalid_fails(self):
        with tempfile.TemporaryDirectory() as tmp:
            server = ChatServer(0, Path(tmp) / 'data')
            try:
                self.assertEqual(server.agent.router.checkpoints.listing(str(uuid4())), [])
                with self.assertRaises(APIError):
                    server.agent.router.checkpoints.listing('not-a-uuid')
            finally:
                server.server_close()

    def test_qa_linked_folder_project_mount_beats_global_browser_bridge(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            server = ChatServer(0, root / 'data')
            try:
                folder_p = root / 'proj_only'
                folder_p.mkdir()
                (folder_p / 'x.txt').write_text('project-bound', encoding='utf-8')
                p1 = server.agent.router.projects.create('P1')
                p2 = server.agent.router.projects.create('P2')
                lf = server.agent.router.linked_folder
                lf.connect({'mode': 'browser', 'session_id': 'sess-global', 'name': 'GlobalBrowser'})
                lf.connect({'mode': 'server', 'root': str(folder_p), 'project_id': p2['id']})
                # P2 has an explicit project mount -> must not be shadowed by global browser bridge
                self.assertEqual(lf.status(p2['id'])['mode'], 'server')
                self.assertEqual(lf.status(p2['id'])['scope'], 'project')
                # P1 has no project mount -> falls back to global browser bridge
                self.assertEqual(lf.status(p1['id'])['mode'], 'browser')
                self.assertEqual(lf.status(p1['id'])['scope'], 'global')
            finally:
                server.server_close()

    def test_qa_usage_event_cumulative_totals_and_no_spurious_unknown_on_steer(self):
        with tempfile.TemporaryDirectory() as tmp:
            server = ChatServer(0, Path(tmp) / 'data')
            try:
                chat = {
                    'id': str(uuid4()), 'title': 'Steer Usage Test', 'revision': 0, 'shared': True, 'concepts': [],
                    'model': 'gpt-6.1-sol', 'reasoning_effort': 'low',
                    'messages': [
                        {'id': str(uuid4()), 'role': 'user', 'content': 'run', 'status': 'complete'},
                        {'id': str(uuid4()), 'role': 'assistant', 'content': '', 'status': 'pending'},
                    ],
                }
                saved, _ = server.vault.save(chat)
                calls = [0]
                run_ready = threading.Event()
                def fake_gen(history, config, tools, instructions, on_delta, cancelled, set_upstream,
                             purpose='tool_loop', on_retry=None, on_thinking=None):
                    calls[0] += 1
                    run_ready.wait(2)
                    if calls[0] == 1:
                        # Simulate live steer interrupt during first call before receipt
                        server.agent.steer_run(run_holder[0]['id'], {'message': 'switch now', 'interrupt_now': True})
                        raise Cancelled()
                    return {
                        'id': 'resp-after-steer', 'items': [{'type': 'message', 'content': [{'type': 'output_text', 'text': 'switched'}]}],
                        'calls': [], 'text': 'switched', 'model': 'gpt-6.1-sol',
                        'usage': {'input_tokens': 200, 'output_tokens': 50, 'total_tokens': 250, 'input_tokens_details': {'cached_tokens': 100}},
                    }
                run_holder = []
                server.agent.transport.generate = fake_gen
                run = server.agent.create({
                    'chat_id': saved['id'], 'answer_id': saved['messages'][1]['id'],
                    'revision': saved['revision'], 'request_id': saved['messages'][1]['id'],
                })
                run_holder.append(run)
                run_ready.set()
                for _ in range(100):
                    pub = server.agent.store.public(run['id'])
                    if pub['status'] in ('completed', 'failed', 'cancelled'):
                        break
                    time.sleep(0.05)
                pub = server.agent.store.public(run['id'])
                self.assertEqual(pub['status'], 'completed')
                self.assertEqual(pub['unknown_usage_requests'], 0)
                usage_events = [e for e in server.agent.store.events(run['id'], limit=100) if e['type'] == 'usage']
                self.assertEqual(len(usage_events), 1)
                self.assertEqual(usage_events[0]['data']['run_total_tokens'], 250)
                self.assertEqual(usage_events[0]['data']['run_cached_input_tokens'], 100)
            finally:
                server.server_close()

    def test_claude_cached_request_never_caches_deferred_tools_and_fallbacks_400(self):
        from agent.anthropic import cached_request, tools_for

        # 1. Deferred tools + tool_search must NEVER receive cache_control; cache_control goes on last non-deferred core tool
        raw_tools = [
            {'type': 'function', 'name': 'read_file', 'description': 'read', 'parameters': {'type': 'object', 'properties': {}}},
            {'type': 'function', 'name': 'run_command', 'description': 'run', 'parameters': {'type': 'object', 'properties': {}}},
            {'type': 'tool_search', 'execution': 'server'},
            {'type': 'function', 'name': 'git_status', 'description': 'git', 'parameters': {'type': 'object', 'properties': {}}, 'defer_loading': True},
            {'type': 'function', 'name': 'browser_open', 'description': 'web', 'parameters': {'type': 'object', 'properties': {}}, 'defer_loading': True},
        ]
        body = {
            'tools': tools_for(raw_tools),
            'system': 'sys',
            'messages': [{'role': 'user', 'content': [{'type': 'text', 'text': 'hello'}]}],
        }
        cached = cached_request(body)
        for tool in cached['tools']:
            if tool.get('defer_loading'):
                self.assertNotIn('cache_control', tool)
            if str(tool.get('type', '')).startswith('tool_search_tool_'):
                self.assertNotIn('cache_control', tool)
        self.assertIn('cache_control', cached['tools'][1])  # run_command (last non-deferred core tool)

        # Edge case: all tools deferred -> no cache_control added, no crash
        all_deferred = cached_request({
            'tools': [{'name': 'only_deferred', 'input_schema': {}, 'defer_loading': True}],
            'messages': [{'role': 'user', 'content': [{'type': 'text', 'text': 'hi'}]}],
        })
        self.assertNotIn('cache_control', all_deferred['tools'][0])

        # 2. 400 fallback for tool_search / defer_loading rejection strips tool_search & defer_loading and retries once
        models = type('M', (), {'key': lambda self: 'sk-ant-test', 'details': lambda self, m: MODEL_INFO})()
        transport = ClaudeTransport(models)
        sent = []
        calls = [0]

        def fake_open_tool_search_400(req, timeout=180):
            calls[0] += 1
            sent.append(json.loads(req.data.decode('utf-8')))
            if calls[0] == 1:
                raise HTTPError(
                    req.full_url, 400, 'Bad Request', {},
                    io.BytesIO(b'{"error":{"type":"invalid_request_error","message":"tools.2: tool_search_tool_bm25_20251119 requires beta header secret-payload"}}'),
                )
            return claude_stream([{'type': 'text', 'text': 'Fallback OK'}])

        with patch('agent.anthropic.request.build_opener') as opener:
            opener.return_value.open.side_effect = fake_open_tool_search_400
            res = transport.generate(
                [{'role': 'user', 'content': 'go'}],
                {'model': 'claude-fable-5-2', 'reasoning_effort': 'high', 'max_output_tokens': 4096, 'show_thinking': False},
                raw_tools, 'sys', lambda t: None, lambda: False, lambda u: None,
            )
        self.assertEqual(res['text'], 'Fallback OK')
        self.assertEqual(len(sent), 2)
        self.assertTrue(any(t.get('defer_loading') for t in sent[0]['tools']))
        self.assertFalse(any(t.get('defer_loading') for t in sent[1]['tools']))
        self.assertFalse(any(str(t.get('type', '')).startswith('tool_search_tool_') for t in sent[1]['tools']))

        # 3. 400 fallback for thinking.display='summarized' switches to 'omitted' and retries once
        sent.clear()
        calls[0] = 0

        def fake_open_display_400(req, timeout=180):
            calls[0] += 1
            sent.append(json.loads(req.data.decode('utf-8')))
            if calls[0] == 1:
                raise HTTPError(
                    req.full_url, 400, 'Bad Request', {},
                    io.BytesIO(b'{"error":{"type":"invalid_request_error","message":"thinking.display: summarized is not supported for this model private-secret"}}'),
                )
            return claude_stream([{'type': 'text', 'text': 'Display fallback OK'}])

        with patch('agent.anthropic.request.build_opener') as opener:
            opener.return_value.open.side_effect = fake_open_display_400
            res = transport.generate(
                [{'role': 'user', 'content': 'go'}],
                {'model': 'claude-fable-5-2', 'reasoning_effort': 'high', 'max_output_tokens': 4096, 'show_thinking': True},
                [], 'sys', lambda t: None, lambda: False, lambda u: None,
            )
        self.assertEqual(res['text'], 'Display fallback OK')
        self.assertEqual(sent[0]['thinking']['display'], 'summarized')
        self.assertEqual(sent[1]['thinking']['display'], 'omitted')

        # 4. Safe diagnostic hint without leaking raw provider details
        with patch('agent.anthropic.request.build_opener') as opener:
            opener.return_value.open.side_effect = HTTPError(
                'https://api.anthropic.com/v1/messages', 400, 'Bad Request', {},
                io.BytesIO(b'{"error":{"type":"invalid_request_error","message":"prompt is too long: 999999 tokens > 200000 private-secret"}}'),
            )
            with self.assertRaises(APIError) as ctx:
                transport.generate(
                    [{'role': 'user', 'content': 'go'}],
                    {'model': 'claude-fable-5-2', 'reasoning_effort': 'high', 'max_output_tokens': 4096},
                    [], 'sys', lambda t: None, lambda: False, lambda u: None,
                )
        self.assertEqual(ctx.exception.status, 400)
        self.assertIn('문맥', ctx.exception.message)
        self.assertNotIn('private-secret', ctx.exception.message)


if __name__ == '__main__':
    unittest.main()
