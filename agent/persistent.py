"""Model-agnostic Persistent Goal Loop harness (Execute -> Evaluate -> Pivot -> Loop).

Supports:
- Goal & initial direction injection with structured handoff across iterations
- Self-evaluation & direction/alignment review (fresh-context or same-context)
- Automatic pivot on direction drift or repeated stalls
- Live user interrupts (immediate direction steering, goal edits, pause/resume)
- Subagent delegation during persistent runs
- Durable SQLite state + live SSE events
"""
from copy import deepcopy
import json
from pathlib import Path
import threading
import time
from uuid import uuid4

from config import validate_effort, validate_model
from provider import APIError
from .files import redact
from .store import encode, now

DEFAULTS = {
    'enabled': False,
    'goal': '',
    'direction': '',
    'max_iterations': 8,
    'max_steps_per_iteration': 25,
    'max_minutes': 120,
    'max_cost_usd': None,
    'allow_subagents': True,
    'allow_write_subagents': False,
    'evaluator_mode': 'fresh',
    'evaluator_model': '',
    'evaluator_effort': 'default',
    'reset_context_between_iterations': True,
    'pivot_after_stalls': 2,
    'require_project_check': True,
}

EVAL_VERDICTS = ('achieved', 'continue', 'pivot', 'blocked')
ALIGNMENTS = ('achieved', 'on_track', 'drifting', 'stalled')

EVALUATION_TOOL = {
    'type': 'function',
    'name': 'submit_evaluation',
    'description': (
        'Record the objective self-evaluation for the completed persistent iteration. '
        'Call this tool exactly once with an honest assessment grounded in observed workspace evidence.'
    ),
    'strict': True,
    'parameters': {
        'type': 'object',
        'properties': {
            'verdict': {'type': 'string', 'enum': list(EVAL_VERDICTS)},
            'progress_percent': {'type': 'integer'},
            'goal_alignment': {'type': 'string', 'enum': list(ALIGNMENTS)},
            'summary': {'type': 'string'},
            'evidence_checked': {'type': 'array', 'items': {'type': 'string'}},
            'gaps': {'type': 'array', 'items': {'type': 'string'}},
            'pivot_reason': {'type': 'string'},
            'next_direction': {'type': 'string'},
        },
        'required': [
            'verdict', 'progress_percent', 'goal_alignment', 'summary',
            'evidence_checked', 'gaps', 'pivot_reason', 'next_direction',
        ],
        'additionalProperties': False,
    },
}

EVALUATOR_INSTRUCTIONS = '''You are the Persistent Goal Evaluator.
Evaluate the latest execution iteration objectively against the Goal, Completion Criteria, Active Direction, User Steering Directives, and Actual Observed Evidence.
Rules:
- Never inflate progress or declare "achieved" without concrete observed evidence (file changes, command/test results, or verified deliverables).
- Trust and inspect the Observed Workspace & Execution Facts section carefully: it is authoritative harness telemetry containing actual workspace files, recorded file edits, tool calls with paths/commands/exit codes and stdout/stderr tails, subagent summaries, and iteration progress commentary.
- If the user injected new steering directives or updated the goal/direction, treat them as authoritative and verify whether they have been satisfied.
- Choose verdict="achieved" ONLY when all goal requirements and verification checks are genuinely complete.
- Choose verdict="pivot" when the current approach is stuck, repeating failed attempts, drifting from the goal/direction, or needs a structural strategy change. Explain clearly in pivot_reason and provide a concrete revised strategy in next_direction.
- Choose verdict="blocked" ONLY when progress genuinely cannot continue without human input, missing credentials, or an external decision.
- Otherwise choose verdict="continue" with concrete remaining gaps and the focused next_direction for the next iteration.
- Write summary, gaps, pivot_reason, and next_direction in the user's language (Korean if the goal/prompt is Korean).
- Call submit_evaluation exactly once.
'''

DDL = '''
CREATE TABLE IF NOT EXISTS persistent_states(
    run_id TEXT PRIMARY KEY,
    state TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
'''


class SteerInterrupt(Exception):
    """Raised when a user live-interrupts an in-flight model call to steer or pause."""


def validate_settings(value, *, partial=False):
    if value is None:
        return {} if partial else dict(DEFAULTS)
    if not isinstance(value, dict):
        raise APIError('Persistent 설정 형식을 확인하세요.')
    unknown = set(value) - set(DEFAULTS)
    if unknown:
        raise APIError('알 수 없는 Persistent 설정 항목입니다: ' + ', '.join(sorted(unknown)))
    result = {} if partial else dict(DEFAULTS)
    for field in ('enabled', 'allow_subagents', 'allow_write_subagents',
                  'reset_context_between_iterations', 'require_project_check'):
        if field in value:
            if type(value[field]) is not bool:
                raise APIError(f'Persistent 설정({field})은 참/거짓 값이어야 합니다.')
            result[field] = value[field]
    for field, limit in (('goal', 8000), ('direction', 8000)):
        if field in value:
            if not isinstance(value[field], str) or len(value[field]) > limit:
                raise APIError(f'Persistent 설정({field})은 {limit}자 이하 문자열이어야 합니다.')
            result[field] = value[field].strip()
    int_bounds = (
        ('max_iterations', 1, 50, '최대 반복 횟수는 1~50 사이여야 합니다.'),
        ('max_steps_per_iteration', 3, 60, '반복당 최대 스텝은 3~60 사이여야 합니다.'),
        ('max_minutes', 5, 1440, '최대 실행 시간은 5~1440분(24시간) 사이여야 합니다.'),
        ('pivot_after_stalls', 1, 10, '자동 피벗 정체 임계치는 1~10회 사이여야 합니다.'),
    )
    for field, low, high, message in int_bounds:
        if field in value:
            raw = value[field]
            if type(raw) is not int or not low <= raw <= high:
                raise APIError(message)
            result[field] = raw
    if 'max_cost_usd' in value:
        raw = value['max_cost_usd']
        if raw is None or raw == '':
            result['max_cost_usd'] = None
        else:
            if type(raw) not in (int, float) or not 0.01 <= float(raw) <= 10000.0:
                raise APIError('최대 비용 한도(USD)는 0.01~10000 사이의 숫자여야 합니다.')
            result['max_cost_usd'] = round(float(raw), 4)
    if 'evaluator_mode' in value:
        if value['evaluator_mode'] not in ('fresh', 'same'):
            raise APIError('평가 방식은 fresh 또는 same 중 하나여야 합니다.')
        result['evaluator_mode'] = value['evaluator_mode']
    if 'evaluator_model' in value:
        raw = value['evaluator_model']
        if not isinstance(raw, str):
            raise APIError('평가 모델 형식을 확인하세요.')
        raw = raw.strip()
        if raw:
            try:
                raw = validate_model(raw)
            except ValueError as exc:
                raise APIError(str(exc)) from exc
        result['evaluator_model'] = raw
    if 'evaluator_effort' in value:
        raw = value['evaluator_effort']
        model = result.get('evaluator_model') or None
        try:
            result['evaluator_effort'] = validate_effort(raw, model)
        except ValueError as exc:
            raise APIError(str(exc)) from exc
    return result


class PersistentSettings:
    def __init__(self, data_dir):
        self.path = Path(data_dir) / 'agent' / 'persistent-settings.json'
        self.lock = threading.RLock()

    def load(self):
        with self.lock:
            if not self.path.exists():
                return dict(DEFAULTS)
            try:
                raw = json.loads(self.path.read_text(encoding='utf-8'))
            except (OSError, ValueError):
                return dict(DEFAULTS)
            try:
                return validate_settings(raw, partial=False)
            except APIError:
                return dict(DEFAULTS)

    def save(self, value):
        from knowledge import atomic_text
        with self.lock:
            merged = self.load() | validate_settings(value, partial=True)
            checked = validate_settings(merged, partial=False)
            self.path.parent.mkdir(parents=True, exist_ok=True)
            atomic_text(self.path, json.dumps(checked, ensure_ascii=False, indent=2) + '\n')
            return checked


def initial_state(config, settings, *, start_ts=None):
    started = time.time() if start_ts is None else float(start_ts)
    goal = (settings.get('goal') or '').strip() or (config.get('prompt') or '').strip()
    direction = (settings.get('direction') or '').strip()
    return {
        'enabled': True,
        'phase': 'initializing',
        'iteration': 1,
        'max_iterations': settings['max_iterations'],
        'max_steps_per_iteration': settings['max_steps_per_iteration'],
        'max_minutes': settings['max_minutes'],
        'max_cost_usd': settings.get('max_cost_usd'),
        'started_ts': started,
        'deadline_ts': started + settings['max_minutes'] * 60,
        'goal': goal,
        'original_goal': goal,
        'direction': direction,
        'current_strategy': direction,
        'progress_percent': 0,
        'stall_count': 0,
        'pivot_count': 0,
        'paused': False,
        'pause_reason': '',
        'in_iteration': False,
        'iteration_step_start': 0,
        'last_execution_summary': '',
        'evaluations': [],
        'steerings': [],
        'handoffs': [],
        'feed': [],
        'allow_subagents': bool(settings.get('allow_subagents', True)),
        'allow_write_subagents': bool(settings.get('allow_write_subagents', False)),
        'evaluator_mode': settings.get('evaluator_mode', 'fresh'),
        'evaluator_model': settings.get('evaluator_model', ''),
        'evaluator_effort': settings.get('evaluator_effort', 'default'),
        'reset_context_between_iterations': bool(settings.get('reset_context_between_iterations', True)),
        'pivot_after_stalls': settings.get('pivot_after_stalls', 2),
        'require_project_check': bool(settings.get('require_project_check', True)),
        'updated_at': now(),
    }


def public_state(state):
    if not state:
        return None
    view = deepcopy(state)
    now_ts = time.time()
    view['elapsed_seconds'] = max(0, int(now_ts - state.get('started_ts', now_ts)))
    view['remaining_seconds'] = max(0, int(state.get('deadline_ts', now_ts) - now_ts))
    view['pending_steerings'] = sum(1 for item in state.get('steerings', []) if item.get('status') == 'pending')
    return view


def parse_evaluation(response):
    """Extract normalized evaluation dict from tool call or text fallback."""
    for call in response.get('calls', []):
        if call.get('name') == 'submit_evaluation':
            try:
                raw = json.loads(call.get('arguments') or '{}')
                if isinstance(raw, dict):
                    return normalize_evaluation(raw)
            except ValueError:
                pass
    text = (response.get('text') or '').strip()
    if text:
        start = text.find('{')
        end = text.rfind('}')
        if start >= 0 and end > start:
            try:
                raw = json.loads(text[start:end + 1])
                if isinstance(raw, dict):
                    return normalize_evaluation(raw)
            except ValueError:
                pass
    return normalize_evaluation({
        'verdict': 'continue',
        'progress_percent': 0,
        'goal_alignment': 'on_track',
        'summary': text[:1200] if text else '평가를 구조화하지 못해 다음 반복으로 이어갑니다.',
        'evidence_checked': [],
        'gaps': ['목표 달성 여부를 다시 확인하세요.'],
        'pivot_reason': '',
        'next_direction': '현재 목표와 남은 요구사항을 점검하고 검증 가능한 단계를 완료하세요.',
    })


def normalize_evaluation(raw):
    verdict = raw.get('verdict')
    if verdict not in EVAL_VERDICTS:
        verdict = 'continue'
    alignment = raw.get('goal_alignment')
    if alignment not in ALIGNMENTS:
        alignment = 'achieved' if verdict == 'achieved' else 'drifting' if verdict == 'pivot' else 'on_track'
    try:
        pct = int(raw.get('progress_percent', 0))
    except (TypeError, ValueError):
        pct = 0
    pct = max(0, min(100, pct))
    if verdict == 'achieved' and pct < 100:
        pct = 100
    def clean_list(key, limit=10):
        items = raw.get(key)
        if not isinstance(items, list):
            return []
        return [redact(str(item).strip())[:400] for item in items if str(item).strip()][:limit]
    return {
        'verdict': verdict,
        'progress_percent': pct,
        'goal_alignment': alignment,
        'summary': redact(str(raw.get('summary') or '').strip())[:1600] or '반복 작업 완료',
        'evidence_checked': clean_list('evidence_checked', 12),
        'gaps': clean_list('gaps', 12),
        'pivot_reason': redact(str(raw.get('pivot_reason') or '').strip())[:800],
        'next_direction': redact(str(raw.get('next_direction') or '').strip())[:1200],
    }


def mission_context(state):
    """Build the Persistent Mission & Steering frame injected into each execution iteration."""
    lines = [
        f"[Persistent Goal Harness · Iteration {state['iteration']}/{state['max_iterations']}]",
        f"Goal & Completion Criteria:\n{state['goal']}",
    ]
    if state.get('direction'):
        lines.append(f"Direction & Constraints:\n{state['direction']}")
    if state.get('current_strategy') and state['current_strategy'] != state.get('direction'):
        lines.append(f"Active Strategy (Post-Pivot):\n{state['current_strategy']}")
    applied = [item for item in state.get('steerings', []) if item.get('status') == 'applied']
    if applied:
        recent = applied[-5:]
        steer_lines = [f"- [Iter {s.get('applied_at_iteration', '?')}] {s['message']}" for s in recent if s.get('message')]
        if steer_lines:
            lines.append("Authoritative User Steering Directives (HIGHEST PRIORITY):\n" + '\n'.join(steer_lines))
    evals = state.get('evaluations', [])
    if evals:
        last = evals[-1]
        lines.append(
            f"Latest Self-Evaluation (Iteration {last['iteration']}): "
            f"verdict={last['verdict']}, progress={last['progress_percent']}%, alignment={last['goal_alignment']}\n"
            f"Summary: {last['summary']}"
        )
        if last.get('pivot_reason'):
            lines.append(f"PIVOT REQUIRED — Reason: {last['pivot_reason']}")
        if last.get('gaps'):
            lines.append("Remaining Gaps:\n" + '\n'.join(f"- {gap}" for gap in last['gaps']))
        if last.get('next_direction'):
            lines.append(f"Next Iteration Focus:\n{last['next_direction']}")
    if state.get('handoffs'):
        recent_handoffs = state['handoffs'][-4:]
        lines.append(
            "Previous Iteration Handoffs:\n"
            + '\n'.join(f"- [Iter {h['iteration']}] {h['summary']}" for h in recent_handoffs)
        )
    subagent_note = (
        "Subagents (`spawn_tasks`) are enabled: delegate independent research, parallel implementation, or independent review when helpful."
        if state.get('allow_subagents')
        else "Work directly without spawning subagents."
    )
    lines.append(
        "Execution Rules:\n"
        "- Work concretely toward the Goal using real tools, edits, and verification commands.\n"
        "- Report progress naturally in the user's language directly in your response text as you complete milestones, as if updating the user in an ongoing chat.\n"
        "- If the user sends a message during execution (a question, status inquiry, feedback, or new direction), directly answer or acknowledge their message first in clear prose, then seamlessly incorporate it and continue.\n"
        f"- {subagent_note}\n"
        "- At the end of this iteration, present a factual summary of what you completed, observed verification results, and any remaining gaps so the Evaluation pass can accurately judge completion or pivot."
    )
    return '\n\n'.join(lines)


def evaluation_prompt(state, execution_summary, observed_facts):
    """Build the clean-context evaluation prompt grounded in real workspace facts."""
    parts = [
        f"## Persistent Evaluation Request (Iteration {state['iteration']} of {state['max_iterations']})",
        f"### Goal & Completion Criteria\n{state['goal']}",
    ]
    if state.get('direction'):
        parts.append(f"### Direction & Constraints\n{state['direction']}")
    if state.get('current_strategy') and state['current_strategy'] != state.get('direction'):
        parts.append(f"### Current Strategy\n{state['current_strategy']}")
    steerings = [s for s in state.get('steerings', []) if s.get('message')]
    if steerings:
        parts.append(
            "### User Steering History\n"
            + '\n'.join(f"- [{s.get('status')}] {s['message']}" for s in steerings[-6:])
        )
    if state.get('evaluations'):
        prev = state['evaluations'][-3:]
        parts.append(
            "### Previous Evaluations\n"
            + '\n'.join(
                f"- Iter {e['iteration']}: {e['verdict']} ({e['progress_percent']}%, {e['goal_alignment']}) — {e['summary']}"
                for e in prev
            )
        )
    parts.append(
        "### Observed Workspace & Execution Facts (Authoritative Harness Telemetry)\n"
        + json.dumps(observed_facts, ensure_ascii=False, indent=2)
    )
    parts.append(
        f"### Latest Iteration Output (Iteration {state['iteration']})\n"
        + (execution_summary[:12000] if execution_summary else '(No final text emitted; inspect observed facts above.)')
    )
    parts.append(
        "Inspect the facts strictly against the Goal and Direction. "
        "Call `submit_evaluation` once with verdict (`achieved`, `continue`, `pivot`, or `blocked`)."
    )
    return '\n\n'.join(parts)


class PersistentController:
    """Thread-safe persistent state store + live interrupt/pause synchronization."""

    def __init__(self, store, data_dir):
        self.store = store
        self.settings_store = PersistentSettings(data_dir)
        self.lock = threading.RLock()
        self._steer_signals = {}
        self._wake_events = {}
        with self.store.connect() as db:
            db.executescript(DDL)

    def settings(self):
        return self.settings_store.load()

    def configure(self, body):
        return self.settings_store.save(body)

    def get(self, run_id):
        with self.lock:
            with self.store.connect() as db:
                row = db.execute('SELECT state FROM persistent_states WHERE run_id=?', (run_id,)).fetchone()
            return json.loads(row['state']) if row else None

    def save(self, run_id, state, *, emit=True, event_type='persistent.state'):
        with self.lock:
            state['updated_at'] = now()
            with self.store.connect() as db:
                db.execute(
                    'INSERT OR REPLACE INTO persistent_states(run_id, state, updated_at) VALUES(?,?,?)',
                    (run_id, encode(state), state['updated_at']),
                )
                if emit:
                    self.store._event(db, run_id, event_type, public_state(state))
            return state

    def update(self, run_id, mutator, *, emit=True, event_type='persistent.state'):
        """Atomically reload latest state, apply mutator, and persist without clobbering concurrent steer/pause writes."""
        with self.lock:
            state = self.get(run_id)
            if state is None:
                return None
            mutator(state)
            return self.save(run_id, state, emit=emit, event_type=event_type)

    def register(self, run_id):
        with self.lock:
            self._steer_signals.setdefault(run_id, threading.Event())
            self._wake_events.setdefault(run_id, threading.Event())

    def forget(self, run_id):
        with self.lock:
            self._steer_signals.pop(run_id, None)
            self._wake_events.pop(run_id, None)

    def steer_signal(self, run_id):
        with self.lock:
            return self._steer_signals.setdefault(run_id, threading.Event())

    def wake_event(self, run_id):
        with self.lock:
            return self._wake_events.setdefault(run_id, threading.Event())

    def clear_steer_signal(self, run_id):
        with self.lock:
            sig = self._steer_signals.get(run_id)
            if sig:
                sig.clear()

    def has_interrupt(self, run_id):
        with self.lock:
            sig = self._steer_signals.get(run_id)
            return bool(sig and sig.is_set())

    def append_feed(self, run_id, kind, text, *, iteration=None, meta=None, emit=True):
        cleaned = redact(str(text or '').strip())
        if not cleaned:
            return None
        def _append(state):
            feed = state.setdefault('feed', [])
            feed.append({
                'id': str(uuid4()),
                'kind': kind,
                'iteration': state['iteration'] if iteration is None else iteration,
                'text': cleaned[:8000],
                'meta': dict(meta) if isinstance(meta, dict) else {},
                'created_at': now(),
            })
            if len(feed) > 120:
                del feed[:-120]
        return self.update(run_id, _append, emit=emit, event_type='persistent.state')

    def steer(self, run_id, body, interrupt_cb):
        if not isinstance(body, dict):
            raise APIError('방향 수정 요청 형식을 확인하세요.')
        message = (body.get('message') or '').strip() if isinstance(body.get('message'), str) else ''
        goal = body.get('goal')
        direction = body.get('direction')
        interrupt_now = bool(body.get('interrupt_now', True))
        resume = bool(body.get('resume', True))
        if goal is not None:
            if not isinstance(goal, str) or len(goal) > 8000:
                raise APIError('목표는 8000자 이하 문자열이어야 합니다.')
            goal = goal.strip()
        if direction is not None:
            if not isinstance(direction, str) or len(direction) > 8000:
                raise APIError('방향성은 8000자 이하 문자열이어야 합니다.')
            direction = direction.strip()
        if len(message) > 8000:
            raise APIError('지시 내용은 8000자 이하여야 합니다.')
        if not message and goal is None and direction is None:
            raise APIError('방향 수정 내용, 목표, 또는 진행 방향 중 하나를 입력하세요.')
        with self.lock:
            state = self.get(run_id)
            if not state:
                raise APIError('Persistent 실행 중인 작업이 아닙니다.', 404)
            entry = {
                'id': str(uuid4()),
                'kind': 'steer',
                'message': redact(message) if message else (
                    '목표/방향성 업데이트'
                ),
                'goal': redact(goal) if goal else None,
                'direction': redact(direction) if direction is not None else None,
                'interrupt_now': interrupt_now,
                'status': 'pending',
                'applied_at_iteration': None,
                'created_at': now(),
            }
            state.setdefault('steerings', []).append(entry)
            feed = state.setdefault('feed', [])
            feed.append({
                'id': str(uuid4()),
                'kind': 'user',
                'iteration': state.get('iteration', 1),
                'text': entry['message'],
                'meta': {
                    'steer_id': entry['id'],
                    'interrupt_now': interrupt_now,
                    'status': 'pending',
                },
                'created_at': entry['created_at'],
            })
            if len(feed) > 120:
                del feed[:-120]
            if goal:
                state['goal'] = redact(goal)
            if direction is not None:
                state['direction'] = redact(direction)
                state['current_strategy'] = redact(direction)
            if resume and state.get('paused'):
                state['paused'] = False
                state['pause_reason'] = ''
            self.save(run_id, state, emit=True, event_type='persistent.steered')
            self.store.event(run_id, 'progress.report', {
                'phase': 'steer',
                'text': ('즉시 방향 수정 요청: ' if interrupt_now else '다음 스텝 반영 예약: ') + (entry['message'][:180]),
                'kind': 'activity',
            })
            self.wake_event(run_id).set()
            if interrupt_now:
                self.steer_signal(run_id).set()
                interrupt_cb(run_id)
            return public_state(state)

    def cancel_steer(self, run_id, steer_id):
        if not isinstance(steer_id, str) or not steer_id.strip():
            raise APIError('취소할 메시지 ID를 확인하세요.')
        with self.lock:
            state = self.get(run_id)
            if not state:
                raise APIError('Persistent 실행 중인 작업이 아닙니다.', 404)
            steerings = state.get('steerings', [])
            target = next((item for item in steerings if item.get('id') == steer_id), None)
            if not target:
                raise APIError('대기 중인 메시지를 찾을 수 없습니다.', 404)
            if target.get('status') != 'pending':
                raise APIError('이미 반영된 메시지는 취소할 수 없습니다.', 409)
            state['steerings'] = [item for item in steerings if item.get('id') != steer_id]
            state['feed'] = [
                item for item in state.get('feed', [])
                if not (item.get('kind') == 'user' and (item.get('meta') or {}).get('steer_id') == steer_id)
            ]
            self.save(run_id, state, emit=True, event_type='persistent.state')
            return public_state(state)

    def escalate_steer(self, run_id, steer_id, interrupt_cb):
        if not isinstance(steer_id, str) or not steer_id.strip():
            raise APIError('즉시 반영할 메시지 ID를 확인하세요.')
        with self.lock:
            state = self.get(run_id)
            if not state:
                raise APIError('Persistent 실행 중인 작업이 아닙니다.', 404)
            target = next((item for item in state.get('steerings', []) if item.get('id') == steer_id), None)
            if not target:
                raise APIError('대기 중인 메시지를 찾을 수 없습니다.', 404)
            if target.get('status') != 'pending':
                return public_state(state)
            target['interrupt_now'] = True
            for feed_item in state.get('feed', []):
                meta = feed_item.get('meta') or {}
                if feed_item.get('kind') == 'user' and meta.get('steer_id') == steer_id:
                    meta['interrupt_now'] = True
                    feed_item['meta'] = meta
            if state.get('paused'):
                state['paused'] = False
                state['pause_reason'] = ''
            self.save(run_id, state, emit=True, event_type='persistent.steered')
            self.wake_event(run_id).set()
            self.steer_signal(run_id).set()
            interrupt_cb(run_id)
            return public_state(state)

    def pause(self, run_id, body, interrupt_cb):
        reason = ''
        interrupt_now = True
        if isinstance(body, dict):
            if isinstance(body.get('reason'), str):
                reason = redact(body['reason'].strip())[:400]
            if 'interrupt_now' in body:
                interrupt_now = bool(body['interrupt_now'])
        with self.lock:
            state = self.get(run_id)
            if not state:
                raise APIError('Persistent 실행 중인 작업이 아닙니다.', 404)
            state['paused'] = True
            state['pause_reason'] = reason or '사용자가 일시 정지했습니다.'
            if state['phase'] not in ('achieved', 'stopped', 'failed', 'budget_exhausted'):
                state['phase'] = 'paused'
            self.save(run_id, state, emit=True, event_type='persistent.state')
            self.store.event(run_id, 'progress.report', {
                'phase': 'paused',
                'text': '일시 정지 요청됨 · 방향 수정 후 재개할 수 있습니다.',
                'kind': 'activity',
            })
            if interrupt_now:
                self.steer_signal(run_id).set()
                interrupt_cb(run_id)
            return public_state(state)

    def resume_run(self, run_id):
        with self.lock:
            state = self.get(run_id)
            if not state:
                raise APIError('Persistent 실행 중인 작업이 아닙니다.', 404)
            state['paused'] = False
            state['pause_reason'] = ''
            if state['phase'] == 'paused':
                state['phase'] = 'executing'
            self.save(run_id, state, emit=True, event_type='persistent.state')
            self.store.event(run_id, 'progress.report', {
                'phase': 'persistent',
                'text': f"Persistent 재개됨 (반복 {state['iteration']}/{state['max_iterations']})",
                'kind': 'activity',
            })
            self.wake_event(run_id).set()
            return public_state(state)

    def consume_pending_steerings(self, run_id, iteration):
        with self.lock:
            state = self.get(run_id)
            if not state:
                return [], None
            applied = []
            applied_ids = set()
            for item in state.get('steerings', []):
                if item.get('status') == 'pending':
                    item['status'] = 'applied'
                    item['applied_at_iteration'] = iteration
                    applied.append(item)
                    if item.get('id'):
                        applied_ids.add(item['id'])
            if applied:
                for feed_item in state.get('feed', []):
                    meta = feed_item.get('meta') or {}
                    if feed_item.get('kind') == 'user' and meta.get('steer_id') in applied_ids:
                        meta['status'] = 'applied'
                        meta['applied_at_iteration'] = iteration
                        feed_item['meta'] = meta
                self.save(run_id, state, emit=True, event_type='persistent.state')
            return applied, state
