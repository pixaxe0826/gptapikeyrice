"""Structured interactive user clarification questions (ask_user_question)."""
import json
import time
from uuid import uuid4

from provider import APIError
from .files import redact
from .store import encode, now
from .transport import Cancelled

S = {'type': 'string'}
B = {'type': 'boolean'}

ASK_USER_QUESTION_TOOL = {
    'type': 'function',
    'name': 'ask_user_question',
    'description': (
        'Ask the user 1 to 6 concise multiple-choice clarification questions and pause until they answer. '
        'Use in Plan or Act mode whenever requirements or design choices are genuinely ambiguous. '
        'Put the recommended option first prefixed with "(추천) " or "(Recommended) ". '
        'Each question automatically supports a free-text "Other" input when allow_other is true.'
    ),
    'strict': True,
    'parameters': {
        'type': 'object',
        'properties': {
            'title': S,
            'questions': {
                'type': 'array',
                'minItems': 1,
                'maxItems': 6,
                'items': {
                    'type': 'object',
                    'properties': {
                        'id': S,
                        'question': S,
                        'options': {
                            'type': 'array',
                            'minItems': 2,
                            'maxItems': 8,
                            'items': S,
                        },
                        'is_multi_select': B,
                        'allow_other': B,
                    },
                    'required': ['id', 'question', 'options', 'is_multi_select', 'allow_other'],
                    'additionalProperties': False,
                },
            },
        },
        'required': ['title', 'questions'],
        'additionalProperties': False,
    },
}


def validate_questions_payload(args):
    """Validate and normalize ask_user_question tool arguments."""
    title = (args.get('title') or '').strip()[:140] or '확인이 필요한 사항'
    raw_questions = args.get('questions')
    if not isinstance(raw_questions, list) or not 1 <= len(raw_questions) <= 6:
        raise APIError('질문은 1~6개여야 합니다.')
    cleaned = []
    seen_ids = set()
    for idx, item in enumerate(raw_questions):
        if not isinstance(item, dict):
            raise APIError('질문 형식이 올바르지 않습니다.')
        qid = (item.get('id') or f'q{idx + 1}').strip()[:64]
        if not qid or qid in seen_ids:
            qid = f'q{idx + 1}'
        seen_ids.add(qid)
        qtext = redact((item.get('question') or '').strip())[:600]
        if not qtext:
            raise APIError('질문 내용을 입력하세요.')
        raw_opts = item.get('options')
        if not isinstance(raw_opts, list) or not 2 <= len(raw_opts) <= 8:
            raise APIError('각 질문에는 2~8개의 선택지가 필요합니다.')
        options = []
        for opt in raw_opts:
            if not isinstance(opt, str) or not opt.strip():
                raise APIError('선택지는 비어 있지 않은 문자열이어야 합니다.')
            options.append(redact(opt.strip())[:240])
        cleaned.append({
            'id': qid,
            'question': qtext,
            'options': options,
            'is_multi_select': bool(item.get('is_multi_select', False)),
            'allow_other': bool(item.get('allow_other', True)),
        })
    return redact(title), cleaned


class UserQuestions:
    """Durable pause/resume user clarification workflow for agent runs."""

    def __init__(self, router):
        self.router = router
        self.store = router.store

    def ask(self, args, run, cancelled, *, timeout_seconds=3600):
        if run.get('parent_run_id'):
            raise APIError('하위 에이전트는 사용자에게 직접 질문할 수 없습니다. 상위 에이전트로 질문을 반환하세요.', 403)
        config = run.get('config') or {}
        if config.get('unattended') and not config.get('client_session'):
            return {
                'status': 'unavailable',
                'reason': 'Unattended/scheduled run cannot prompt user interactively. Proceed using the recommended default option and document your assumption.',
            }
        title, questions = validate_questions_payload(args)
        question_id = str(uuid4())
        stamp = now()
        with self.store.connect() as db:
            db.execute(
                '''INSERT INTO user_questions(id, run_id, title, questions, status, answers, created_at, answered_at)
                   VALUES(?,?,?,?,?,NULL,?,NULL)''',
                (question_id, run['id'], title, encode(questions), 'pending', stamp),
            )
        self.store.transition(run['id'], 'waiting_question', f'사용자 답변 대기 · {title}')
        payload = {'id': question_id, 'title': title, 'questions': questions, 'created_at': stamp}
        self.store.event(run['id'], 'question.requested', payload)
        self.store.event(run['id'], 'progress.report', {
            'phase': 'question', 'text': f'사용자 답변 대기 중 · {title}', 'kind': 'activity',
        })

        deadline = time.monotonic() + timeout_seconds
        try:
            while time.monotonic() < deadline:
                if cancelled():
                    with self.store.connect() as db:
                        db.execute(
                            "UPDATE user_questions SET status='cancelled', answered_at=? WHERE id=? AND status='pending'",
                            (now(), question_id),
                        )
                    raise Cancelled()
                with self.store.connect() as db:
                    row = db.execute(
                        'SELECT status, answers FROM user_questions WHERE id=?',
                        (question_id,),
                    ).fetchone()
                if not row:
                    raise APIError('질문 상태를 찾을 수 없습니다.', 404)
                if row['status'] == 'answered':
                    self.store.transition(run['id'], 'running')
                    return {
                        'status': 'answered',
                        'question_id': question_id,
                        'answers': json.loads(row['answers']) if row['answers'] else [],
                    }
                if row['status'] == 'dismissed':
                    self.store.transition(run['id'], 'running')
                    return {
                        'status': 'dismissed',
                        'question_id': question_id,
                        'note': 'User skipped the questions and asked to proceed with your recommended defaults.',
                    }
                time.sleep(0.2)
            with self.store.connect() as db:
                db.execute(
                    "UPDATE user_questions SET status='timed_out', answered_at=? WHERE id=? AND status='pending'",
                    (now(), question_id),
                )
            self.store.transition(run['id'], 'running')
            raise APIError('사용자 답변 대기 시간이 끝났습니다.')
        except Cancelled:
            raise

    def respond(self, question_id, body):
        """Record user answers or skip/dismiss a pending question card."""
        if not isinstance(body, dict):
            raise APIError('답변 형식이 올바르지 않습니다.')
        dismissed = bool(body.get('dismissed', False))
        with self.store.connect() as db:
            row = db.execute('SELECT * FROM user_questions WHERE id=?', (question_id,)).fetchone()
            if not row:
                raise APIError('질문 요청을 찾을 수 없습니다.', 404)
            if row['status'] != 'pending':
                raise APIError('이미 응답한 질문입니다.', 409)
            questions = json.loads(row['questions'])
            qmap = {q['id']: q for q in questions}
            cleaned_answers = []
            if not dismissed:
                raw_answers = body.get('answers')
                if not isinstance(raw_answers, list):
                    raise APIError('답변 목록이 필요합니다.')
                by_id = {}
                for item in raw_answers:
                    if not isinstance(item, dict):
                        raise APIError('각 답변 형식을 확인하세요.')
                    qid = str(item.get('id') or '')
                    if qid not in qmap:
                        continue
                    qdef = qmap[qid]
                    selected = item.get('selected', [])
                    if isinstance(selected, str):
                        selected = [selected] if selected else []
                    if not isinstance(selected, list):
                        raise APIError('선택 항목 형식을 확인하세요.')
                    valid_opts = set(qdef['options'])
                    chosen = [opt for opt in selected if isinstance(opt, str) and opt in valid_opts]
                    if not qdef['is_multi_select'] and len(chosen) > 1:
                        chosen = chosen[:1]
                    other = (item.get('other') or '').strip()[:2000] if qdef.get('allow_other', True) else ''
                    by_id[qid] = {
                        'id': qid,
                        'question': qdef['question'],
                        'selected': chosen,
                        'other': other,
                    }
                for qdef in questions:
                    entry = by_id.get(qdef['id'])
                    if not entry or (not entry['selected'] and not entry['other']):
                        raise APIError(f'질문에 답변을 선택하거나 입력해 주세요: {qdef["question"][:60]}')
                    cleaned_answers.append(entry)
            new_status = 'dismissed' if dismissed else 'answered'
            stamp = now()
            changed = db.execute(
                "UPDATE user_questions SET status=?, answers=?, answered_at=? WHERE id=? AND status='pending'",
                (new_status, encode(cleaned_answers), stamp, question_id),
            ).rowcount
            if not changed:
                raise APIError('이미 처리된 질문입니다.', 409)
        self.store.event(row['run_id'], 'question.resolved', {
            'id': question_id,
            'status': new_status,
            'answers': cleaned_answers,
        })
        return {'ok': True, 'id': question_id, 'status': new_status, 'answers': cleaned_answers}

    def pending_for_run(self, run_id):
        with self.store.connect() as db:
            rows = db.execute(
                "SELECT id, title, questions, status, created_at FROM user_questions WHERE run_id=? AND status='pending' ORDER BY created_at ASC",
                (run_id,),
            ).fetchall()
        return [
            {
                'id': r['id'], 'title': r['title'],
                'questions': json.loads(r['questions']),
                'status': r['status'], 'created_at': r['created_at'],
            }
            for r in rows
        ]
