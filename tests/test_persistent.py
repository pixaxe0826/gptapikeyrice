"""Persistent Goal Loop tests: settings, execute->evaluate->pivot loop, live steering, pause/resume, subagents, check gate."""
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
from agent.persistent import DEFAULTS, PersistentSettings, validate_settings
from agent.store import TERMINAL
from agent.transport import Cancelled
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


def eval_response(verdict, progress, alignment, summary, *, pivot_reason='', next_direction='', gaps=None, evidence=None):
    return make_response(
        name='submit_evaluation',
        args={
            'verdict': verdict,
            'progress_percent': progress,
            'goal_alignment': alignment,
            'summary': summary,
            'evidence_checked': evidence or [],
            'gaps': gaps or [],
            'pivot_reason': pivot_reason,
            'next_direction': next_direction,
        },
    )


class PersistentSettingsTests(TestCase):
    def test_defaults_validation_and_persistence(self):
        with TemporaryDirectory() as tmp:
            store = PersistentSettings(Path(tmp))
            self.assertEqual(store.load(), DEFAULTS)
            saved = store.save({
                'enabled': True,
                'goal': '모든 테스트 통과',
                'direction': '단계별 구현',
                'max_iterations': 12,
                'max_steps_per_iteration': 15,
                'max_minutes': 240,
                'allow_subagents': True,
                'evaluator_mode': 'fresh',
                'pivot_after_stalls': 3,
            })
            self.assertTrue(saved['enabled'])
            self.assertEqual(saved['goal'], '모든 테스트 통과')
            self.assertEqual(saved['max_iterations'], 12)
            self.assertEqual(store.load()['max_minutes'], 240)

            with self.assertRaises(APIError):
                validate_settings({'max_iterations': 99})
            with self.assertRaises(APIError):
                validate_settings({'max_minutes': 2})
            with self.assertRaises(APIError):
                validate_settings({'evaluator_mode': 'invalid'})
            with self.assertRaises(APIError):
                validate_settings({'unknown_field': 1})


class PersistentRunnerTests(TestCase):
    def setUp(self):
        self.folder = self.enterContext(TemporaryDirectory())
        self.server = ChatServer(0, Path(self.folder))
        self.addCleanup(self.server.server_close)
        self.manager = self.server.agent
        self.router = self.manager.router
        self.router.organizer.set_enabled(False)
        self.project = self.router.projects.create('Persistent Project')['id']
        self.router.files.write(self.project, 'notes.txt', 'Initial project note.\n')

    def start_persistent(self, prompt='목표 달성 테스트', persistent=None, model='gpt-6.1-sol', effort='xhigh'):
        user_id, answer_id = str(uuid4()), str(uuid4())
        chat = {
            'id': str(uuid4()),
            'title': prompt[:40],
            'model': model,
            'reasoning_effort': effort,
            'run_mode': 'act',
            'messages': [
                {'id': user_id, 'role': 'user', 'content': prompt, 'status': 'complete'},
                {'id': answer_id, 'role': 'assistant', 'content': '', 'status': 'pending'},
            ],
        }
        chat, _ = self.server.vault.save(chat)
        cfg = {'enabled': True, 'max_iterations': 5, 'max_steps_per_iteration': 10, 'max_minutes': 60, 'require_project_check': False}
        if persistent:
            cfg.update(persistent)
        return self.manager.create({
            'chat_id': chat['id'],
            'answer_id': answer_id,
            'revision': chat['revision'],
            'project_id': self.project,
            'persistent': cfg,
        })['id']

    def eventually(self, predicate, seconds=12):
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline:
            val = predicate()
            if val:
                return val
            time.sleep(0.03)
        self.fail('Condition was not met before deadline.')

    def finish(self, run_id):
        self.eventually(lambda: self.manager.store.get(run_id)['status'] in TERMINAL)
        return self.manager.store.get(run_id)

    def test_execute_evaluate_pivot_and_achieve_loop(self):
        seen_prompts = []
        eval_calls = {'count': 0}

        class Transport:
            def generate(self, history, config, tools, instructions, on_delta, cancelled, set_upstream, purpose='tool_loop'):
                if purpose == 'persistent_eval':
                    eval_calls['count'] += 1
                    n = eval_calls['count']
                    if n == 1:
                        return eval_response('continue', 40, 'on_track', '1차 초안 완료', gaps=['핵심 로직 구현 필요'], next_direction='핵심 모듈 작성')
                    if n == 2:
                        return eval_response('pivot', 45, 'drifting', '기존 방식 병목 발견', pivot_reason='단순 폴링 대신 이벤트 기반으로 전환 필요', next_direction='이벤트 기반 구조로 피벗')
                    return eval_response('achieved', 100, 'achieved', '모든 목표와 검증 완료')
                joined = '\n'.join(str(m.get('content', '')) for m in history)
                seen_prompts.append(joined)
                idx = len(seen_prompts)
                on_delta(f'Iteration {idx} work done.')
                return make_response(text=f'Iteration {idx} work done.')

        self.manager.transport = Transport()
        run_id = self.start_persistent(
            prompt='고성능 작업 큐 구현',
            persistent={'goal': '이벤트 기반 큐 완성', 'direction': '초기엔 간단하게 시작', 'reset_context_between_iterations': True},
        )
        final = self.finish(run_id)
        self.assertEqual(final['status'], 'completed')
        self.assertEqual(eval_calls['count'], 3)
        self.assertEqual(len(seen_prompts), 3)
        # Verify iteration 3 received the pivot rationale and revised strategy in a fresh handoff context.
        self.assertIn('PIVOT REQUIRED', seen_prompts[2])
        self.assertIn('이벤트 기반 구조로 피벗', seen_prompts[2])

        pstate = self.manager.persistent_status(run_id)
        self.assertEqual(pstate['phase'], 'achieved')
        self.assertEqual(pstate['progress_percent'], 100)
        self.assertEqual(pstate['pivot_count'], 1)
        self.assertEqual(len(pstate['evaluations']), 3)
        events = [e['type'] for e in self.manager.store.events(run_id, limit=200)]
        self.assertIn('persistent.context_reset', events)
        self.assertIn('persistent.evaluation', events)

    def test_auto_pivot_after_consecutive_stalls(self):
        eval_calls = {'count': 0}

        class Transport:
            def generate(self, history, config, tools, instructions, on_delta, cancelled, set_upstream, purpose='tool_loop'):
                if purpose == 'persistent_eval':
                    eval_calls['count'] += 1
                    if eval_calls['count'] in (1, 2):
                        return eval_response('continue', 30, 'stalled', '진척 없음', next_direction='접근 재검토')
                    return eval_response('achieved', 100, 'achieved', '전략 전환 후 해결')
                return make_response(text='시도 완료')

        self.manager.transport = Transport()
        run_id = self.start_persistent(persistent={'pivot_after_stalls': 2, 'max_iterations': 4})
        final = self.finish(run_id)
        self.assertEqual(final['status'], 'completed')
        pstate = self.manager.persistent_status(run_id)
        self.assertEqual(pstate['evaluations'][1]['verdict'], 'pivot')
        self.assertEqual(pstate['pivot_count'], 1)

    def test_live_user_interrupt_steering_redirects_in_flight_model(self):
        entered = threading.Event()
        steered_seen = threading.Event()
        captured_histories = []

        class Transport:
            def generate(self, history, config, tools, instructions, on_delta, cancelled, set_upstream, purpose='tool_loop'):
                if purpose == 'persistent_eval':
                    return eval_response('achieved', 100, 'achieved', '사용자 방향 반영 완료')
                joined = '\n'.join(str(m.get('content', '')) for m in history)
                captured_histories.append(joined)
                if len(captured_histories) == 1:
                    entered.set()
                    deadline = time.monotonic() + 8
                    while time.monotonic() < deadline:
                        if cancelled():
                            raise Cancelled()
                        time.sleep(0.02)
                    raise AssertionError('Expected live steer interrupt to cancel in-flight call')
                if 'GraphQL로 방향 전환' in joined:
                    steered_seen.set()
                return make_response(text='GraphQL 스키마로 전환하여 완료했습니다.')

        self.manager.transport = Transport()
        run_id = self.start_persistent(prompt='API 서버 설계', persistent={'direction': 'REST 우선'})
        self.assertTrue(entered.wait(5))

        updated = self.manager.steer_persistent(run_id, {
            'message': 'REST 말고 GraphQL로 방향 전환해 줘',
            'direction': 'GraphQL 우선 설계',
            'interrupt_now': True,
        })
        self.assertEqual(updated['direction'], 'GraphQL 우선 설계')
        self.assertTrue(steered_seen.wait(5))

        final = self.finish(run_id)
        self.assertEqual(final['status'], 'completed')
        pstate = self.manager.persistent_status(run_id)
        self.assertEqual(pstate['steerings'][0]['status'], 'applied')
        self.assertEqual(pstate['steerings'][0]['applied_at_iteration'], 1)

    def test_pause_and_resume_persistent_run(self):
        entered = threading.Event()

        class Transport:
            def __init__(self):
                self.calls = 0

            def generate(self, history, config, tools, instructions, on_delta, cancelled, set_upstream, purpose='tool_loop'):
                if purpose == 'persistent_eval':
                    return eval_response('achieved', 100, 'achieved', '재개 후 목표 달성')
                self.calls += 1
                if self.calls == 1:
                    entered.set()
                    deadline = time.monotonic() + 8
                    while time.monotonic() < deadline:
                        if cancelled():
                            raise Cancelled()
                        time.sleep(0.02)
                return make_response(text='일시 정지 후 재개하여 완료했습니다.')

        self.manager.transport = Transport()
        run_id = self.start_persistent(prompt='장기 리팩터링')
        self.assertTrue(entered.wait(5))
        self.manager.pause_persistent(run_id, {'reason': '중간 검토 중', 'interrupt_now': True})
        self.eventually(lambda: (self.manager.persistent_status(run_id) or {}).get('phase') == 'paused')

        self.manager.resume_persistent(run_id)
        final = self.finish(run_id)
        self.assertEqual(final['status'], 'completed')
        self.assertEqual(self.manager.persistent_status(run_id)['phase'], 'achieved')

    def test_subagent_delegation_inside_persistent_mode(self):
        worker_started = threading.Event()
        outer = self

        class Transport:
            def __init__(self):
                self.parent_calls = 0

            def generate(self, history, config, tools, instructions, on_delta, cancelled, set_upstream, purpose='tool_loop'):
                if purpose == 'persistent_eval':
                    return eval_response('achieved', 100, 'achieved', '서브에이전트 분석 반영 후 완료')
                # Worker call has report_result tool instead of spawn_tasks
                tool_names = {t.get('name') for t in tools}
                if 'report_result' in tool_names:
                    worker_started.set()
                    return make_response(name='report_result', args={
                        'status': 'completed',
                        'summary': 'notes.txt 분석 결과 전달 완료',
                        'findings': [],
                        'files_changed': [],
                        'checks': [],
                        'artifact_ids': [],
                        'questions': [],
                    })
                self.parent_calls += 1
                if self.parent_calls == 1:
                    outer.assertIn('spawn_tasks', tool_names)
                    return make_response(name='spawn_tasks', args={
                        'tasks': [{
                            'task_key': 'analyze-notes',
                            'role': 'Analyst',
                            'objective': 'Inspect notes.txt',
                            'instructions': 'Summarize notes.txt',
                            'background': 'Persistent run subagent test',
                            'decisions': [],
                            'read_paths': ['notes.txt'],
                            'permission_tier': 'read_only',
                            'write_scope': [],
                            'must_not': ['modify files'],
                            'done_criteria': ['Summary reported'],
                            'return_hints': 'One sentence',
                            'profile': 'default',
                            'limits': {'max_turns': 4, 'timeout_seconds': 30},
                        }],
                    })
                # Second parent call runs in the SAME iteration after worker batch delivery!
                joined = '\n'.join(str(m.get('content', '')) for m in history)
                outer.assertIn('notes.txt 분석 결과 전달 완료', joined)
                return make_response(text='서브에이전트 결과를 종합해 목표를 완료했습니다.')

        self.manager.transport = Transport()
        run_id = self.start_persistent(prompt='서브에이전트와 함께 분석', persistent={'allow_subagents': True})
        final = self.finish(run_id)
        self.assertEqual(final['status'], 'completed')
        self.assertTrue(worker_started.is_set())
        children = self.manager.workers.children(run_id)
        self.assertEqual(len(children), 1)
        self.assertEqual(children[0]['status'], 'completed')
        self.assertEqual(self.manager.persistent_status(run_id)['iteration'], 1)

    def test_project_check_gate_blocks_premature_achieved_verdict(self):
        self.router.projects.configure(self.project, {'check_command': [sys.executable, '-c', 'import sys; sys.exit(0)']})
        eval_calls = {'count': 0}

        class Transport:
            def __init__(self):
                self.exec_calls = 0

            def generate(self, history, config, tools, instructions, on_delta, cancelled, set_upstream, purpose='tool_loop'):
                if purpose == 'persistent_eval':
                    eval_calls['count'] += 1
                    # Evaluator optimistically claims achieved on BOTH iterations,
                    # but iteration 1 has NOT run run_project_check yet!
                    return eval_response('achieved', 100, 'achieved', '작업 완료됨')
                self.exec_calls += 1
                if self.exec_calls == 1:
                    return make_response(text='1차 완료 주장(검사 미실행)')
                if self.exec_calls == 2:
                    return make_response(name='run_project_check', args={})
                return make_response(text='프로젝트 검사 통과 확인 완료')

        self.manager.transport = Transport()
        run_id = self.start_persistent(prompt='검사 통과 필수 작업', persistent={'require_project_check': True, 'max_iterations': 3})
        final = self.finish(run_id)
        self.assertEqual(final['status'], 'completed')
        pstate = self.manager.persistent_status(run_id)
        # Iteration 1 must have been overridden from 'achieved' to 'continue' by the check gate!
        self.assertEqual(pstate['evaluations'][0]['verdict'], 'continue')
        self.assertEqual(pstate['evaluations'][1]['verdict'], 'achieved')
        self.assertEqual(eval_calls['count'], 2)

    def test_queued_steering_survives_subagent_parking_and_is_applied(self):
        """Regression test for Bug A: steer(interrupt_now=False) during subagent spawn/parking must not be clobbered."""
        outer = self
        run_id_box = {}
        steered_seen = {'ok': False}
        eval_prompt_box = {}

        class Transport:
            def __init__(self):
                self.parent_calls = 0

            def generate(self, history, config, tools, instructions, on_delta, cancelled, set_upstream, purpose='tool_loop'):
                if purpose == 'persistent_eval':
                    eval_prompt_box['prompt'] = '\n'.join(str(m.get('content', '')) for m in history)
                    return eval_response('achieved', 100, 'achieved', '서브에이전트 결과와 완료율 지시 모두 반영 완료')
                tool_names = {t.get('name') for t in tools}
                if 'report_result' in tool_names:
                    return make_response(name='report_result', args={
                        'status': 'completed',
                        'summary': 'notes.txt 검토 완료',
                        'findings': [],
                        'files_changed': [],
                        'checks': [],
                        'artifact_ids': [],
                        'questions': [],
                    })
                self.parent_calls += 1
                if self.parent_calls == 1:
                    # Simulate a user queuing a steer while the parent is mid-step right before workers.park() runs.
                    outer.manager.steer_persistent(run_id_box['id'], {
                        'message': '통계 요약에 완료율(%) 항목도 포함해 줘',
                        'interrupt_now': False,
                    })
                    return make_response(name='spawn_tasks', args={
                        'tasks': [{
                            'task_key': 'review-notes',
                            'role': 'Reviewer',
                            'objective': 'Review notes.txt',
                            'instructions': 'Read notes.txt',
                            'background': 'Concurrent steer regression test',
                            'decisions': [],
                            'read_paths': ['notes.txt'],
                            'permission_tier': 'read_only',
                            'write_scope': [],
                            'must_not': ['modify files'],
                            'done_criteria': ['Reviewed'],
                            'return_hints': 'Brief',
                            'profile': 'default',
                            'limits': {'max_turns': 4, 'timeout_seconds': 30},
                        }],
                    })
                joined = '\n'.join(str(m.get('content', '')) for m in history)
                if '통계 요약에 완료율(%) 항목도 포함해 줘' in joined:
                    steered_seen['ok'] = True
                return make_response(text='완료율(%) 항목까지 반영 완료했습니다.')

        self.manager.transport = Transport()
        run_id = self.start_persistent(prompt='통계 모듈 구현', persistent={'allow_subagents': True})
        run_id_box['id'] = run_id
        final = self.finish(run_id)
        self.assertEqual(final['status'], 'completed')
        self.assertTrue(steered_seen['ok'], 'Parent did not receive queued steering after resuming from subagent')
        pstate = self.manager.persistent_status(run_id)
        self.assertEqual(len(pstate['steerings']), 1)
        self.assertEqual(pstate['steerings'][0]['message'], '통계 요약에 완료율(%) 항목도 포함해 줘')
        self.assertEqual(pstate['steerings'][0]['status'], 'applied')
        self.assertIn('통계 요약에 완료율(%) 항목도 포함해 줘', eval_prompt_box.get('prompt', ''))

    def test_evaluator_receives_rich_tool_outputs_files_and_wrapup_on_step_limit(self):
        """Regression test for Bug B: evaluator must receive file changes, command stdout/stderr, and wrap-up report."""
        self.router.projects.configure(self.project, {'commands': True})
        outer = self
        captured = {'wrapup_tools': None, 'eval_prompt': ''}

        class Transport:
            def __init__(self):
                self.step_calls = 0

            def generate(self, history, config, tools, instructions, on_delta, cancelled, set_upstream, purpose='tool_loop'):
                if purpose == 'persistent_wrapup':
                    captured['wrapup_tools'] = tools
                    return make_response(text='1회차 정리: hello.py/readme.txt 작성 및 테스트 4건 통과(STDOUT_OK).')
                if purpose == 'persistent_eval':
                    captured['eval_prompt'] = '\n'.join(str(m.get('content', '')) for m in history)
                    return eval_response('achieved', 100, 'achieved', '실제 파일과 테스트 출력 확인 완료')
                self.step_calls += 1
                if self.step_calls == 1:
                    return make_response(name='write_file', args={'path': 'hello.py', 'content': 'print("hi")\n', 'expected_hash': None})
                if self.step_calls == 2:
                    return make_response(name='run_command', args={
                        'argv': [sys.executable, '-c', 'import sys; print("STDOUT_OK"); print("Ran 4 tests in 0.001s\\n\\nOK", file=sys.stderr)'],
                        'cwd': '.',
                        'timeout_seconds': 30,
                        'background': False,
                    })
                if self.step_calls == 3:
                    return make_response(name='write_file', args={'path': 'readme.txt', 'content': 'done\n', 'expected_hash': None})
                return make_response(text='완료')

        self.manager.transport = Transport()
        run_id = self.start_persistent(
            prompt='hello.py 작성 및 테스트',
            persistent={'max_iterations': 2, 'max_steps_per_iteration': 3, 'require_project_check': False},
        )
        final = self.finish(run_id)
        self.assertEqual(final['status'], 'completed')
        self.assertEqual(captured['wrapup_tools'], [])
        ep = captured['eval_prompt']
        self.assertIn('"hit_step_limit": true', ep)
        self.assertIn('hello.py', ep)
        self.assertIn('readme.txt', ep)
        self.assertIn('STDOUT_OK', ep)
        self.assertIn('Ran 4 tests in 0.001s', ep)
        self.assertIn('"exit_code": 0', ep)
        self.assertIn('1회차 정리: hello.py/readme.txt 작성', ep)
        self.assertNotIn('(No final text emitted', ep)

    def test_queued_steering_applied_at_next_step_within_same_iteration(self):
        outer = self
        run_id_box = {}
        second_step_history = {}

        class Transport:
            def __init__(self):
                self.calls = 0

            def generate(self, history, config, tools, instructions, on_delta, cancelled, set_upstream, purpose='tool_loop'):
                if purpose == 'persistent_eval':
                    return eval_response('achieved', 100, 'achieved', 'JSON 형식 반영 완료')
                self.calls += 1
                if self.calls == 1:
                    outer.manager.steer_persistent(run_id_box['id'], {
                        'message': '출력은 JSON 형식으로 정리해 줘',
                        'interrupt_now': False,
                    })
                    return make_response(name='read_file', args={'path': 'notes.txt', 'offset': 1, 'limit': 20})
                second_step_history['text'] = '\n'.join(str(m.get('content', '')) for m in history)
                return make_response(text='{"status": "ok"}')

        self.manager.transport = Transport()
        run_id = self.start_persistent(prompt='notes.txt 요약', persistent={'max_steps_per_iteration': 5})
        run_id_box['id'] = run_id
        final = self.finish(run_id)
        self.assertEqual(final['status'], 'completed')
        self.assertIn('출력은 JSON 형식으로 정리해 줘', second_step_history.get('text', ''))
        pstate = self.manager.persistent_status(run_id)
        self.assertEqual(pstate['steerings'][0]['status'], 'applied')
        self.assertEqual(pstate['steerings'][0]['applied_at_iteration'], 1)

    def test_conversational_feed_and_prompt_as_goal_without_separate_goal_field(self):
        """Verify create() initializes persistent state eagerly, uses chat prompt as goal, and records feed items."""
        outer = self
        run_id_box = {}
        eval_calls = {'n': 0}

        class Transport:
            def __init__(self):
                self.exec_calls = 0

            def generate(self, history, config, tools, instructions, on_delta, cancelled, set_upstream, purpose='tool_loop'):
                if purpose == 'persistent_eval':
                    eval_calls['n'] += 1
                    if eval_calls['n'] == 1:
                        return eval_response('continue', 50, 'on_track', '1단계 완료 및 중간 보고 확인', next_direction='2단계 마무리')
                    return eval_response('achieved', 100, 'achieved', '사용자 질문 응답 및 목표 달성')
                self.exec_calls += 1
                if self.exec_calls == 1:
                    return make_response(text='1단계 작업 결과를 보고드립니다.')
                if self.exec_calls == 2:
                    outer.manager.steer_persistent(run_id_box['id'], {
                        'message': '지금까지 어떤 파일을 수정했어?',
                        'interrupt_now': False,
                    })
                    return make_response(name='read_file', args={'path': 'notes.txt', 'offset': 1, 'limit': 10}, text='파일을 확인 중입니다.')
                joined = '\n'.join(str(m.get('content', '')) for m in history)
                outer.assertIn('지금까지 어떤 파일을 수정했어?', joined)
                outer.assertIn('Respond directly and concisely', joined)
                return make_response(text='현재 notes.txt를 확인했고 모든 목표를 완료했습니다.')

        self.manager.transport = Transport()
        user_id, answer_id = str(uuid4()), str(uuid4())
        prompt_text = '일반 프롬프트로 바로 시작하는 Persistent 목표'
        chat = {
            'id': str(uuid4()),
            'title': prompt_text[:40],
            'model': 'gpt-6.1-sol',
            'reasoning_effort': 'xhigh',
            'run_mode': 'act',
            'messages': [
                {'id': user_id, 'role': 'user', 'content': prompt_text, 'status': 'complete'},
                {'id': answer_id, 'role': 'assistant', 'content': '', 'status': 'pending'},
            ],
        }
        chat, _ = self.server.vault.save(chat)
        created = self.manager.create({
            'chat_id': chat['id'],
            'answer_id': answer_id,
            'revision': chat['revision'],
            'project_id': self.project,
            'persistent': {'enabled': True, 'goal': '', 'direction': '', 'max_iterations': 3, 'require_project_check': False},
        })
        run_id_box['id'] = created['id']
        # Eagerly initialized persistent state must be present on create() response!
        self.assertIsNotNone(created.get('persistent'))
        self.assertEqual(created['persistent']['goal'], prompt_text)

        final = self.finish(created['id'])
        self.assertEqual(final['status'], 'completed')
        pstate = self.manager.persistent_status(created['id'])
        kinds = [item['kind'] for item in pstate['feed']]
        self.assertIn('assistant', kinds)
        self.assertIn('eval', kinds)
        self.assertIn('user', kinds)
        user_items = [item for item in pstate['feed'] if item['kind'] == 'user']
        self.assertEqual(user_items[0]['text'], '지금까지 어떤 파일을 수정했어?')
        self.assertEqual(user_items[0]['meta']['status'], 'applied')

    def test_cancel_and_escalate_pending_steer(self):
        entered = threading.Event()
        escalated_seen = threading.Event()

        class Transport:
            def __init__(self):
                self.calls = 0

            def generate(self, history, config, tools, instructions, on_delta, cancelled, set_upstream, purpose='tool_loop'):
                if purpose == 'persistent_eval':
                    return eval_response('achieved', 100, 'achieved', '즉시 반영 업그레이드 후 완료')
                self.calls += 1
                if self.calls == 1:
                    entered.set()
                    deadline = time.monotonic() + 8
                    while time.monotonic() < deadline:
                        if cancelled():
                            raise Cancelled()
                        time.sleep(0.02)
                    raise AssertionError('Expected escalated steer to interrupt in-flight generation')
                joined = '\n'.join(str(m.get('content', '')) for m in history)
                if 'JSON 형식으로 바꿔 줘' in joined and '취소할 지시' not in joined:
                    escalated_seen.set()
                return make_response(text='JSON 형식으로 변경해 완료했습니다.')

        self.manager.transport = Transport()
        run_id = self.start_persistent(prompt='출력 포맷 작업')
        self.assertTrue(entered.wait(5))

        # Queue 2 safe steers (interrupt_now=False), cancel the first, escalate the second!
        s1 = self.manager.steer_persistent(run_id, {'message': '취소할 지시', 'interrupt_now': False})
        s1_id = s1['steerings'][-1]['id']
        after_cancel = self.manager.cancel_persistent_steer(run_id, {'steer_id': s1_id})
        self.assertEqual(after_cancel['steerings'], [])
        self.assertEqual([f for f in after_cancel['feed'] if f['kind'] == 'user'], [])

        s2 = self.manager.steer_persistent(run_id, {'message': 'JSON 형식으로 바꿔 줘', 'interrupt_now': False})
        s2_id = s2['steerings'][-1]['id']
        self.manager.escalate_persistent_steer(run_id, {'steer_id': s2_id})
        self.assertTrue(escalated_seen.wait(5))

        final = self.finish(run_id)
        self.assertEqual(final['status'], 'completed')
        pstate = self.manager.persistent_status(run_id)
        self.assertEqual(len(pstate['steerings']), 1)
        self.assertEqual(pstate['steerings'][0]['message'], 'JSON 형식으로 바꿔 줘')
        self.assertEqual(pstate['steerings'][0]['status'], 'applied')


if __name__ == '__main__':
    import unittest
    unittest.main()
