"""Comprehensive tests for P0 (1-4) and P1 (5-8) harness upgrades."""
from contextlib import ExitStack
from datetime import datetime, timezone
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import threading
import time
import unittest
from uuid import uuid4

from agent.automations import describe_cron, next_occurrences, next_run_after, parse_cron
from agent.context import (
    COMPACTION_HEADING,
    apply_manual_compaction,
    build_chat_context_snapshot,
    context_metrics,
    manual_compact_chat,
)
from agent.diff_review import parse_unified_diff
from agent.mentions import resolve_mentions_for_model, search_mentions, validate_mentions
from agent.policy import PLAN_TOOLS
from agent.runner import RunManager
from agent.tools import ToolRouter
from config import Settings
from knowledge import KnowledgeVault
from provider import APIError


class FakeUsage:
    def __init__(self):
        self.records = []

    def record(self, *args, **kwargs):
        self.records.append((args, kwargs))


class FakeTransport:
    def __init__(self, responder):
        self.responder = responder
        self.calls = []

    def generate(self, history, config, tools, instructions, on_delta, cancelled, on_upstream, on_thinking=None, **kwargs):
        self.calls.append({'history': history, 'config': config, 'tools': tools, 'instructions': instructions, **kwargs})
        return self.responder(history, config, tools, instructions)


class FakeServer:
    def __init__(self, root: Path, responder=None):
        self.settings = Settings(root)
        self.vault = KnowledgeVault(root)
        self.usage = FakeUsage()
        self.state_lock = threading.RLock()
        self.active_chats = set()
        self.claude = None
        self.store = None
        self.transport = FakeTransport(responder or (lambda h, c, t, i: {
            'id': 'resp_' + str(uuid4())[:8],
            'model': c.get('model', 'gpt-6.1-sol'),
            'text': '요약 결과: 핵심 목표와 결정사항 유지.',
            'items': [{'type': 'message', 'role': 'assistant', 'content': [{'type': 'output_text', 'text': '완료'}]}],
            'calls': [],
            'usage': {'input_tokens': 120, 'output_tokens': 30, 'total_tokens': 150},
        }))
        self.agent = RunManager(self, root, transport=self.transport)
        self.agent.router = ToolRouter(self.agent, root, Path(__file__).resolve().parents[1])
        self.agent.activate_workers()

    def close(self):
        self.agent.close()


class HarnessP0P1Tests(unittest.TestCase):
    # ---- P0-1: Context Window Meter & Manual /compact ----
    def test_p0_1_context_meter_and_manual_compact(self):
        with TemporaryDirectory() as tmp:
            server = FakeServer(Path(tmp))
            try:
                router = server.agent.router
                router.organizer.set_enabled(False)
                chat_id = str(uuid4())
                msgs = [
                    {'id': str(uuid4()), 'role': 'user', 'content': '첫 번째 요구사항: 인증은 JWT로 하고 만료는 1시간 ' + ('x' * 600), 'status': 'complete'},
                    {'id': str(uuid4()), 'role': 'assistant', 'content': 'JWT 인증 구조를 설계했습니다. ' + ('y' * 600), 'status': 'complete'},
                    {'id': str(uuid4()), 'role': 'user', 'content': '두 번째 요구사항: SQLite WAL 모드를 켜 주세요. ' + ('z' * 600), 'status': 'complete'},
                    {'id': str(uuid4()), 'role': 'assistant', 'content': 'WAL 모드를 적용했습니다.', 'status': 'complete'},
                ]
                server.vault.save({'id': chat_id, 'title': '컨텍스트 테스트', 'model': 'gpt-6.1-sol', 'messages': msgs})

                before = build_chat_context_snapshot(server.agent, chat_id)
                self.assertEqual(before['model'], 'gpt-6.1-sol')
                self.assertGreater(before['used_tokens'], 100)
                self.assertGreater(before['limit_tokens'], 100_000)
                self.assertTrue(before['can_compact'])
                self.assertIsNone(before['compaction'])

                res = manual_compact_chat(server.agent, chat_id, focus='JWT 만료 시간 유지')
                self.assertIn('compaction', res)
                self.assertEqual(res['compaction']['focus'], 'JWT 만료 시간 유지')
                self.assertLess(res['compaction']['after_tokens'], res['compaction']['before_tokens'])
                self.assertIn('JWT 만료 시간 유지', server.transport.calls[-1]['instructions'])

                after = build_chat_context_snapshot(server.agent, chat_id)
                self.assertIsNotNone(after['compaction'])
                self.assertEqual(after['compacted_count'], 1)
                self.assertLess(after['used_tokens'], before['used_tokens'])

                # Verify manual_compact_chat uses real live run context (incl. tool history) for before_tokens
                run_id_chat = str(uuid4())
                a_id = str(uuid4())
                server.vault.save({'id': run_id_chat, 'title': '실측 압축 테스트', 'model': 'gpt-6.1-sol', 'messages': [
                    {'id': str(uuid4()), 'role': 'user', 'content': '짧은 질문', 'status': 'complete'},
                    {'id': a_id, 'role': 'assistant', 'content': '짧은 답변', 'status': 'complete'},
                ]})
                run_rec, _ = router.store.create(
                    run_id_chat, a_id, str(uuid4()),
                    {'model': 'gpt-6.1-sol', 'reasoning_effort': 'default', 'message_ids': []},
                    [{'role': 'user', 'content': '짧은 질문'}, {'type': 'function_call', 'call_id': 'c1', 'name': 'read_file', 'arguments': '{}'},
                     {'type': 'function_call_output', 'call_id': 'c1', 'output': 'x' * 15000}],
                )
                router.store.event(run_rec['id'], 'context.usage', {
                    'model': 'gpt-6.1-sol', 'used_tokens': 6700, 'limit_tokens': 256000,
                    'window_tokens': 1050000, 'percent': 2.6, 'status': 'ok', 'measured': True,
                })
                router.store.transition(run_rec['id'], 'completed')
                res_tool = manual_compact_chat(server.agent, run_id_chat, focus='도구 결과 유지')
                self.assertGreaterEqual(res_tool['compaction']['before_tokens'], 6700)
                self.assertLess(res_tool['compaction']['after_tokens'], res_tool['compaction']['before_tokens'])

                # Verify apply_manual_compaction replaces older messages with summary heading
                comp = server.agent.store.latest_compaction(chat_id)
                eff, applied = apply_manual_compaction(msgs, comp, lambda m: {'role': m['role'], 'content': m['content']})
                self.assertTrue(applied)
                self.assertTrue(eff[0]['content'].startswith(COMPACTION_HEADING))
                self.assertEqual(len(eff), 3)  # summary + 2 retained messages
            finally:
                server.close()

    # ---- P0-2: Structured ask_user_question ----
    def test_p0_2_ask_user_question_pause_and_resume(self):
        with TemporaryDirectory() as tmp:
            server = FakeServer(Path(tmp))
            try:
                router = server.agent.router
                router.organizer.set_enabled(False)
                self.assertIn('ask_user_question', PLAN_TOOLS)
                project = router.projects.create('QProj')
                chat_id, answer_id = str(uuid4()), str(uuid4())
                run, _ = router.store.create(
                    chat_id, answer_id, str(uuid4()),
                    {'model': 'gpt-6.1-sol', 'reasoning_effort': 'default', 'mode': 'plan'},
                    [], project['id'],
                )

                args = {
                    'title': '인증 방식 선택',
                    'questions': [{
                        'id': 'auth_method',
                        'question': '어떤 인증 방식을 사용할까요?',
                        'options': ['(추천) 세션 쿠키', 'JWT Bearer 토큰', 'API 키'],
                        'is_multi_select': False,
                        'allow_other': True,
                    }],
                }
                result_holder = {}

                def worker():
                    result_holder['out'] = router.questions.ask(args, run, lambda: False, timeout_seconds=10)

                t = threading.Thread(target=worker, daemon=True)
                t.start()

                # Wait until question is pending in DB and public run state
                pending = []
                for _ in range(50):
                    pending = router.questions.pending_for_run(run['id'])
                    if pending:
                        break
                    time.sleep(0.05)
                self.assertEqual(len(pending), 1)
                self.assertEqual(router.store.get(run['id'])['status'], 'waiting_question')
                pub = router.store.public(run['id'])
                self.assertEqual(len(pub.get('pending_questions', [])), 1)

                # Respond from user
                qid = pending[0]['id']
                reply = router.questions.respond(qid, {
                    'dismissed': False,
                    'answers': [{'id': 'auth_method', 'selected': ['(추천) 세션 쿠키'], 'other': 'HttpOnly 필수'}],
                })
                self.assertTrue(reply['ok'])
                t.join(timeout=5)
                self.assertFalse(t.is_alive())
                self.assertEqual(result_holder['out']['status'], 'answered')
                self.assertEqual(result_holder['out']['answers'][0]['selected'], ['(추천) 세션 쿠키'])
                self.assertEqual(result_holder['out']['answers'][0]['other'], 'HttpOnly 필수')
                self.assertEqual(router.store.get(run['id'])['status'], 'running')

                # Unattended mode returns non-blocking unavailable note
                unattended_run = dict(run, config={'unattended': True})
                unatt = router.questions.ask(args, unattended_run, lambda: False)
                self.assertEqual(unatt['status'], 'unavailable')
            finally:
                server.close()

    # ---- P0-3: @-Mentions Autocomplete, Vault Persistence & Context Resolution ----
    def test_p0_3_mentions_search_persist_and_resolve(self):
        with TemporaryDirectory() as tmp:
            server = FakeServer(Path(tmp))
            try:
                router = server.agent.router
                router.organizer.set_enabled(False)
                project = router.projects.create('MentionProj')
                router.files.write(project['id'], 'src/auth.py', 'def verify_token(tok):\n    return tok == "ok"\n', None)
                router.files.write(project['id'], 'README.md', '# Mention Demo\n', None)

                other_chat_id = str(uuid4())
                server.vault.save({
                    'id': other_chat_id,
                    'title': '아키텍처 결정 회의',
                    'messages': [
                        {'id': str(uuid4()), 'role': 'user', 'content': 'DB는 SQLite로 가자', 'status': 'complete'},
                        {'id': str(uuid4()), 'role': 'assistant', 'content': '네, SQLite WAL로 확정했습니다.', 'status': 'complete'},
                    ],
                })

                found = search_mentions(router, project_id=project['id'], query='auth')
                self.assertTrue(any(m['kind'] == 'file' and m['ref'] == 'src/auth.py' for m in found['mentions']))

                found_chat = search_mentions(router, project_id=project['id'], query='아키텍처', kind='chat')
                self.assertTrue(any(m['kind'] == 'chat' and m['ref'] == other_chat_id for m in found_chat['mentions']))

                mentions = validate_mentions([
                    {'kind': 'file', 'ref': 'src/auth.py', 'label': 'src/auth.py', 'project_id': project['id']},
                    {'kind': 'folder', 'ref': 'src', 'label': 'src', 'project_id': project['id']},
                    {'kind': 'chat', 'ref': other_chat_id, 'label': '아키텍처 결정 회의'},
                ])
                self.assertEqual(len(mentions), 3)

                # Persist in KnowledgeVault and reload
                cid = str(uuid4())
                server.vault.save({
                    'id': cid,
                    'title': '멘션 저장 테스트',
                    'messages': [{
                        'id': str(uuid4()), 'role': 'user', 'content': '리뷰해 줘',
                        'status': 'complete', 'mentions': mentions,
                    }],
                })
                reloaded = server.vault.get(cid)
                self.assertEqual(len(reloaded['messages'][0]['mentions']), 3)

                resolved = resolve_mentions_for_model('리뷰해 줘', mentions, router, project_id=project['id'], chat_id=cid)
                self.assertIn('def verify_token', resolved)
                self.assertIn('@folder src', resolved)
                self.assertIn('SQLite WAL로 확정했습니다.', resolved)
            finally:
                server.close()

    # ---- P0-4: Hunk-by-Hunk Diff Review & Single-Hunk Revert ----
    def test_p0_4_diff_review_and_single_hunk_revert(self):
        with TemporaryDirectory() as tmp:
            server = FakeServer(Path(tmp))
            try:
                router = server.agent.router
                router.organizer.set_enabled(False)
                project = router.projects.create('DiffProj')
                original = '\n'.join([f'line_{i} = {i}' for i in range(1, 25)]) + '\n'
                r1 = router.files.write(project['id'], 'calc.py', original, None)

                # Modify two distant hunks (line 2 and line 22)
                updated_lines = original.splitlines()
                updated_lines[1] = 'line_2 = 200  # hunk 1 change'
                updated_lines[21] = 'line_22 = 2200  # hunk 2 change'
                updated = '\n'.join(updated_lines) + '\n'
                r2 = router.files.write(project['id'], 'calc.py', updated, r1['content_hash'])

                review = router.diff_review.inspect(change_id=r2['change_id'])
                self.assertEqual(len(review['files']), 1)
                f = review['files'][0]
                self.assertEqual(len(f['hunks']), 2)
                self.assertTrue(f['can_revert_hunk'])
                self.assertEqual(f['additions'], 2)
                self.assertEqual(f['deletions'], 2)

                # Revert ONLY hunk 1 (keep hunk 2!)
                res = router.diff_review.revert_hunk({
                    'project_id': project['id'],
                    'path': 'calc.py',
                    'hunk': f['hunks'][0],
                })
                self.assertTrue(res['ok'])
                disk_text = router.files.read(project['id'], 'calc.py')['content']
                self.assertIn('line_2 = 2\n', disk_text)
                self.assertIn('line_22 = 2200  # hunk 2 change', disk_text)
            finally:
                server.close()

    # ---- P1-5: Unified Conversation + File /rewind ----
    def test_p1_5_unified_rewind_multi_turn_chain(self):
        with TemporaryDirectory() as tmp:
            server = FakeServer(Path(tmp))
            try:
                router = server.agent.router
                router.organizer.set_enabled(False)
                project = router.projects.create('RewindProj')
                chat_id = str(uuid4())
                u1, a1, u2, a2, u3, a3 = (str(uuid4()) for _ in range(6))

                # Turn 1 creates file v1
                run1, _ = router.store.create(chat_id, a1, str(uuid4()), {'model': 'gpt-6.1-sol', 'reasoning_effort': 'default'}, [], project['id'])
                w1 = router.files.write(project['id'], 'app.txt', 'v1\n', None, run_id=run1['id'])
                router.store.transition(run1['id'], 'completed')

                # Turn 2 edits file v1 -> v2
                run2, _ = router.store.create(chat_id, a2, str(uuid4()), {'model': 'gpt-6.1-sol', 'reasoning_effort': 'default'}, [], project['id'])
                w2 = router.files.write(project['id'], 'app.txt', 'v2\n', w1['content_hash'], run_id=run2['id'])
                router.store.transition(run2['id'], 'completed')

                # Turn 3 edits file v2 -> v3 and creates extra.txt
                run3, _ = router.store.create(chat_id, a3, str(uuid4()), {'model': 'gpt-6.1-sol', 'reasoning_effort': 'default'}, [], project['id'])
                router.files.write(project['id'], 'app.txt', 'v3\n', w2['content_hash'], run_id=run3['id'])
                router.files.write(project['id'], 'extra.txt', 'new\n', None, run_id=run3['id'])
                router.store.transition(run3['id'], 'completed')

                chat, _ = server.vault.save({
                    'id': chat_id,
                    'title': '되감기 테스트',
                    'messages': [
                        {'id': u1, 'role': 'user', 'content': 'v1 만들어', 'status': 'complete'},
                        {'id': a1, 'role': 'assistant', 'content': 'v1 완료', 'status': 'complete'},
                        {'id': u2, 'role': 'user', 'content': 'v2로 고쳐', 'status': 'complete'},
                        {'id': a2, 'role': 'assistant', 'content': 'v2 완료', 'status': 'complete'},
                        {'id': u3, 'role': 'user', 'content': 'v3랑 extra 추가', 'status': 'complete'},
                        {'id': a3, 'role': 'assistant', 'content': 'v3 완료', 'status': 'complete'},
                    ],
                })

                tl = router.rewind.timeline(chat_id)
                self.assertEqual(len(tl['turns']), 6)

                # Preview rewind to a1 (drops Turn 2 & Turn 3 -> restores app.txt to v1 and deletes extra.txt!)
                prev = router.rewind.preview(chat_id, a1)
                self.assertEqual(prev['kept_count'], 2)
                self.assertEqual(prev['removed_count'], 4)
                self.assertTrue(prev['can_restore_files'])
                actions = {f['path']: f['action'] for f in prev['files']}
                self.assertEqual(actions, {'app.txt': 'restore', 'extra.txt': 'delete'})

                res = router.rewind.execute({
                    'chat_id': chat_id,
                    'message_id': a1,
                    'mode': 'both',
                    'revision': prev['revision'],
                    'preview_token': prev['preview_token'],
                })
                self.assertTrue(res['ok'])
                self.assertEqual(res['removed_messages'], 4)
                self.assertEqual(sorted(res['restored_files']), ['app.txt', 'extra.txt'])
                self.assertEqual(router.files.read(project['id'], 'app.txt')['content'], 'v1\n')
                self.assertFalse((Path(project['root']) / 'extra.txt').exists())
                self.assertEqual(len(server.vault.get(chat_id)['messages']), 2)
            finally:
                server.close()

    # ---- P1-6: Rich Side-Pane Artifacts & Offline Mermaid Vendor ----
    def test_p1_6_rich_artifacts_versioning_and_mermaid_bundle(self):
        repo = Path(__file__).resolve().parents[1]
        self.assertTrue((repo / 'static/vendor/mermaid/mermaid.min.js').is_file())
        self.assertTrue((repo / 'static/vendor/mermaid/LICENSE').is_file())

        with TemporaryDirectory() as tmp:
            server = FakeServer(Path(tmp))
            try:
                router = server.agent.router
                router.organizer.set_enabled(False)
                self.assertIn('create_artifact', PLAN_TOOLS)
                self.assertIn('update_artifact', PLAN_TOOLS)
                chat_id = str(uuid4())
                project = router.projects.create('ArtProj')
                run = {'id': str(uuid4()), 'chat_id': chat_id, 'project_id': project['id']}

                created = router.rich_artifacts.execute_tool('create_artifact', {
                    'title': '아키텍처 흐름도',
                    'kind': 'mermaid',
                    'language': 'mermaid',
                    'content': 'flowchart LR\n  A[Client] --> B[Harness]\n',
                }, run)
                self.assertEqual(created['version'], 1)

                updated = router.rich_artifacts.execute_tool('update_artifact', {
                    'artifact_id': created['artifact_id'],
                    'title': '아키텍처 흐름도 v2',
                    'content': 'flowchart LR\n  A[Client] --> B[Harness] --> C[SQLite]\n',
                    'note': 'SQLite 노드 추가',
                }, run)
                self.assertEqual(updated['version'], 2)

                v1 = router.rich_artifacts.get(created['artifact_id'], version=1)
                v2 = router.rich_artifacts.get(created['artifact_id'], version=2)
                self.assertNotIn('SQLite', v1['content'])
                self.assertIn('SQLite', v2['content'])
                self.assertEqual(len(v2['versions']), 2)

                html_art = router.rich_artifacts.create(
                    title='위젯', kind='html', content='<h1>Hello</h1>', chat_id=chat_id,
                )
                self.assertIn('<h1>Hello</h1>', router.rich_artifacts.sandbox_html(html_art['id']))
                self.assertTrue(router.rich_artifacts.delete(html_art['id'])['ok'])
            finally:
                server.close()

    # ---- P1-7: Scheduled Automations (Cron Parser & Trigger) ----
    def test_p1_7_cron_parser_and_automation_trigger(self):
        # Cron expression validation & next_run calculation
        parsed = parse_cron('0 9 * * 1-5')
        self.assertEqual(parsed['hours'], [9])
        self.assertEqual(describe_cron('0 9 * * 1-5'), '평일 09:00')
        # 2026-01-03 is Saturday -> next weekday 09:00 UTC is Monday 2026-01-05 09:00 UTC
        sat = datetime(2026, 1, 3, 10, 0, tzinfo=timezone.utc)
        nxt = next_run_after('0 9 * * 1-5', sat, tz_name='UTC')
        self.assertEqual((nxt.year, nxt.month, nxt.day, nxt.hour, nxt.minute), (2026, 1, 5, 9, 0))
        # Asia/Seoul (KST = UTC+9): Monday 09:00 KST is Monday 00:00 UTC
        nxt_kst = next_run_after('0 9 * * 1-5', sat, tz_name='Asia/Seoul')
        self.assertEqual((nxt_kst.year, nxt_kst.month, nxt_kst.day, nxt_kst.hour, nxt_kst.minute), (2026, 1, 5, 0, 0))
        self.assertEqual(len(next_occurrences('*/15 * * * *', 3, tz_name='UTC', after_dt=sat)), 3)
        with self.assertRaises(APIError):
            parse_cron('invalid cron')

        with TemporaryDirectory() as tmp:
            server = FakeServer(Path(tmp))
            try:
                router = server.agent.router
                router.organizer.set_enabled(False)
                router.automations.close()  # Deterministic manual tick() without background thread race
                project = router.projects.create('AutoProj')
                auto = router.automations.save({
                    'name': '야간 점검',
                    'prompt': '프로젝트 상태를 요약해 줘.',
                    'cron_expr': '0 9 * * *',
                    'project_id': project['id'],
                    'mode': 'plan',
                    'max_cost_usd': 1.5,
                    'enabled': True,
                })
                self.assertEqual(auto['timezone'], 'Asia/Seoul')
                self.assertTrue(auto['enabled'])
                self.assertIsNotNone(auto['next_run_at'])

                # Wire transition callback just like ChatServer does
                server.agent.store.on_transition = router.automations.on_run_transition

                # Force due by setting next_run_at in the past and calling tick()
                with router.store.connect() as db:
                    db.execute("UPDATE automations SET next_run_at='2020-01-01T00:00:00+00:00' WHERE id=?", (auto['id'],))
                launched = router.automations.tick(current_dt=datetime(2026, 6, 1, 12, 0, tzinfo=timezone.utc))
                self.assertEqual(len(launched), 1)
                self.assertTrue(launched[0]['ok'])
                chat = server.vault.get(launched[0]['chat_id'])
                self.assertIn('[자동화] 야간 점검', chat['title'])
                runs = router.automations.runs(auto['id'])
                self.assertEqual(len(runs), 1)
                self.assertEqual(runs[0]['trigger'], 'schedule')

                # Wait briefly for fake run to complete and sync status back to automation_runs
                deadline = time.monotonic() + 5
                while time.monotonic() < deadline:
                    if router.store.get(launched[0]['run_id'])['status'] == 'completed':
                        break
                    time.sleep(0.05)
                self.assertEqual(router.store.get(launched[0]['run_id'])['status'], 'completed')
                self.assertEqual(router.automations.runs(auto['id'])[0]['status'], 'completed')
            finally:
                server.close()

    # ---- P1-8: LSP Built-in AST Analyzer AND Real Stdio JSON-RPC 2.0 LSP Protocol ----
    def test_p1_8_lsp_builtin_and_real_stdio_jsonrpc_server(self):
        with TemporaryDirectory() as tmp:
            server = FakeServer(Path(tmp))
            try:
                router = server.agent.router
                router.organizer.set_enabled(False)
                self.assertIn('lsp_diagnostics', PLAN_TOOLS)
                project = router.projects.create('LspProj')

                # 1. Test built-in Python AST fallback (syntax diagnostics, definition, references, hover, symbols)
                router.files.write(
                    project['id'], 'math_util.py',
                    'def compute_total(a: int, b: int) -> int:\n    """Add two numbers."""\n    return a + b\n\nresult = compute_total(1, 2)\n',
                    None,
                )
                syms = router.lsp.symbols(project['id'], 'math_util.py')
                self.assertEqual(syms['engine'], 'builtin-ast')
                self.assertTrue(any(s['name'] == 'compute_total' and s['kind'] == 'function' for s in syms['symbols']))

                defs = router.lsp.definition(project['id'], 'math_util.py', 5, 12)
                self.assertEqual(defs['definitions'][0]['line'], 1)

                refs = router.lsp.references(project['id'], 'math_util.py', 1, 6)
                self.assertEqual(len(refs['references']), 2)

                hov = router.lsp.hover(project['id'], 'math_util.py', 5, 12)
                self.assertIn('def compute_total', hov['hover'])
                self.assertIn('Add two numbers.', hov['hover'])

                # Syntax error diagnostics + automatic post-edit diagnostics via write_file!
                bad_receipt = router.dispatch('write_file', {
                    'path': 'broken.py', 'content': 'def oops(:\n    pass\n', 'expected_hash': None,
                }, {'id': str(uuid4()), 'project_id': project['id'], 'config': {'mode': 'act'}}, lambda: False, {})
                self.assertIn('lsp_diagnostics', bad_receipt)
                self.assertGreaterEqual(bad_receipt['lsp_diagnostics']['count'], 1)
                self.assertEqual(bad_receipt['lsp_diagnostics']['items'][0]['severity'], 'error')

                # 2. Test REAL JSON-RPC 2.0 stdio LSP server subprocess!
                mock_lsp_script = Path(tmp) / 'mock_lsp_server.py'
                mock_lsp_script.write_text(r'''
import json, sys

def send(obj):
    data = json.dumps(obj).encode('utf-8')
    sys.stdout.buffer.write(f"Content-Length: {len(data)}\r\n\r\n".encode('ascii') + data)
    sys.stdout.buffer.flush()

def read_msg():
    headers = {}
    while True:
        line = sys.stdin.buffer.readline()
        if not line:
            return None
        if line in (b'\r\n', b'\n'):
            break
        k, v = line.decode('ascii').split(':', 1)
        headers[k.strip().lower()] = v.strip()
    n = int(headers.get('content-length', '0'))
    return json.loads(sys.stdin.buffer.read(n).decode('utf-8'))

while True:
    msg = read_msg()
    if msg is None:
        break
    method = msg.get('method')
    if method == 'initialize':
        send({'jsonrpc': '2.0', 'id': msg['id'], 'result': {'capabilities': {'hoverProvider': True, 'definitionProvider': True}}})
    elif method == 'textDocument/didOpen':
        uri = msg['params']['textDocument']['uri']
        send({
            'jsonrpc': '2.0',
            'method': 'textDocument/publishDiagnostics',
            'params': {
                'uri': uri,
                'diagnostics': [{
                    'range': {'start': {'line': 0, 'character': 4}, 'end': {'line': 0, 'character': 10}},
                    'severity': 2,
                    'code': 'MOCK01',
                    'source': 'mock-lsp',
                    'message': 'Mock LSP warning verified',
                }],
            },
        })
    elif method == 'textDocument/hover':
        send({'jsonrpc': '2.0', 'id': msg['id'], 'result': {'contents': {'kind': 'markdown', 'value': '**MockLSP**: `(a: int, b: int) -> int`'}}})
    elif method == 'shutdown':
        send({'jsonrpc': '2.0', 'id': msg['id'], 'result': None})
    elif method == 'exit':
        break
''', encoding='utf-8')

                router.lsp.save_config({'servers': {'python': [sys.executable, str(mock_lsp_script)]}})
                lsp_diag = router.lsp.diagnostics(project['id'], 'math_util.py')
                self.assertTrue(lsp_diag['engine'].startswith('lsp:'))
                self.assertEqual(len(lsp_diag['diagnostics']), 1)
                self.assertEqual(lsp_diag['diagnostics'][0]['code'], 'MOCK01')
                self.assertEqual(lsp_diag['diagnostics'][0]['message'], 'Mock LSP warning verified')

                lsp_hov = router.lsp.hover(project['id'], 'math_util.py', 1, 6)
                self.assertTrue(lsp_hov['engine'].startswith('lsp:'))
                self.assertIn('MockLSP', lsp_hov['hover'])
            finally:
                server.close()


if __name__ == '__main__':
    unittest.main()
