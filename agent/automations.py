"""Scheduled recurring automations (Cron / Routines) backed by SQLite."""
from datetime import datetime, timedelta, timezone
import re
import threading
from uuid import uuid4
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from config import validate_effort, validate_model
from provider import APIError
from .store import now

CRON_ALIASES = {
    '@hourly': '0 * * * *',
    '@daily': '0 9 * * *',
    '@weekly': '0 9 * * 1',
    '@monthly': '0 9 1 * *',
}

MONTH_NAMES = {
    'jan': 1, 'feb': 2, 'mar': 3, 'apr': 4, 'may': 5, 'jun': 6,
    'jul': 7, 'aug': 8, 'sep': 9, 'oct': 10, 'nov': 11, 'dec': 12,
}
DOW_NAMES = {
    'sun': 0, 'mon': 1, 'tue': 2, 'wed': 3, 'thu': 4, 'fri': 5, 'sat': 6,
}

PRESETS = [
    {'id': 'daily_9', 'label': '매일 오전 9시', 'cron': '0 9 * * *'},
    {'id': 'weekdays_9', 'label': '평일 오전 9시', 'cron': '0 9 * * 1-5'},
    {'id': 'hourly', 'label': '매시간 정각', 'cron': '0 * * * *'},
    {'id': 'every_30m', 'label': '30분마다', 'cron': '*/30 * * * *'},
    {'id': 'weekly_mon', 'label': '매주 월요일 오전 9시', 'cron': '0 9 * * 1'},
]


TIMEZONES = [
    {'id': 'Asia/Seoul', 'label': 'Asia/Seoul (한국 · KST)'},
    {'id': 'UTC', 'label': 'UTC (협정 세계시)'},
    {'id': 'Asia/Tokyo', 'label': 'Asia/Tokyo (일본 · JST)'},
    {'id': 'America/Los_Angeles', 'label': 'America/Los_Angeles (미국 서부)'},
    {'id': 'America/New_York', 'label': 'America/New_York (미국 동부)'},
    {'id': 'Europe/London', 'label': 'Europe/London (영국)'},
    {'id': 'local', 'label': '서버 로컬 시간대'},
]
DEFAULT_TIMEZONE = 'Asia/Seoul'


def _resolve_tz(tz_name):
    if not tz_name:
        tz_name = DEFAULT_TIMEZONE
    if tz_name == 'local':
        return datetime.now().astimezone().tzinfo or timezone.utc
    if tz_name.upper() == 'UTC':
        return timezone.utc
    try:
        return ZoneInfo(tz_name)
    except ZoneInfoNotFoundError:
        raise APIError('지원하지 않는 시간대입니다: ' + str(tz_name)) from None


def _parse_field(expr, min_val, max_val, *, names=None, dow=False):
    values = set()
    for part in expr.split(','):
        part = part.strip().lower()
        if not part:
            raise ValueError('빈 크론 항목입니다.')
        step = 1
        if '/' in part:
            base, step_s = part.split('/', 1)
            if not step_s.isdigit() or int(step_s) <= 0:
                raise ValueError('크론 간격(step)을 확인하세요: ' + part)
            step = int(step_s)
        else:
            base = part

        def parse_atom(token):
            if names and token in names:
                return names[token]
            if not re.fullmatch(r'\d+', token):
                raise ValueError('크론 숫자 값을 확인하세요: ' + token)
            num = int(token)
            if dow and num == 7:
                num = 0
            if not min_val <= num <= max_val:
                raise ValueError(f'크론 값 범위({min_val}~{max_val})를 벗어났습니다: {token}')
            return num

        if base == '*':
            start, end = min_val, max_val
        elif '-' in base:
            a, b = base.split('-', 1)
            start, end = parse_atom(a), parse_atom(b)
            if dow and b == '7':
                end = 7
            if start > end:
                raise ValueError('크론 범위 시작값이 끝값보다 큽니다: ' + base)
        else:
            val = parse_atom(base)
            if '/' in part:
                start, end = val, max_val
            else:
                values.add(val % 7 if dow else val)
                continue
        for v in range(start, end + 1, step):
            values.add(v % 7 if dow else v)
    if not values:
        raise ValueError('유효한 크론 값이 없습니다.')
    return values


def parse_cron(expr):
    """Parse a standard 5-field cron expression (minute hour dom month dow)."""
    if not isinstance(expr, str) or not expr.strip():
        raise APIError('크론 표현식을 입력하세요. (예: 0 9 * * *)')
    normalized = CRON_ALIASES.get(expr.strip().lower(), expr.strip())
    fields = normalized.split()
    if len(fields) != 5:
        raise APIError('크론 표현식은 5개 필드(분 시 일 월 요일)여야 합니다. 예: 0 9 * * 1-5')
    try:
        minutes = _parse_field(fields[0], 0, 59)
        hours = _parse_field(fields[1], 0, 23)
        doms = _parse_field(fields[2], 1, 31)
        months = _parse_field(fields[3], 1, 12, names=MONTH_NAMES)
        dows = _parse_field(fields[4], 0, 6, names=DOW_NAMES, dow=True)
    except ValueError as exc:
        raise APIError(str(exc)) from None
    return {
        'raw': normalized,
        'minutes': sorted(minutes),
        'hours': sorted(hours),
        'doms': doms,
        'dom_wild': fields[2] == '*',
        'months': sorted(months),
        'dows': dows,
        'dow_wild': fields[4] == '*',
    }


def _cron_dow(dt):
    # Python weekday(): Mon=0..Sun=6 -> Cron: Sun=0, Mon=1..Sat=6
    return (dt.weekday() + 1) % 7


def _day_matches(parsed, dt):
    dom_ok = dt.day in parsed['doms']
    dow_ok = _cron_dow(dt) in parsed['dows']
    if parsed['dom_wild'] and parsed['dow_wild']:
        return True
    if parsed['dom_wild']:
        return dow_ok
    if parsed['dow_wild']:
        return dom_ok
    return dom_ok or dow_ok


def next_run_after(expr, after_dt=None, *, tz_name=DEFAULT_TIMEZONE):
    """Compute the next UTC datetime strictly after after_dt matching cron expr."""
    parsed = parse_cron(expr)
    tz = _resolve_tz(tz_name)
    base = (after_dt or datetime.now(timezone.utc)).astimezone(tz)
    cur = base.replace(second=0, microsecond=0) + timedelta(minutes=1)
    limit_year = cur.year + 5
    while cur.year <= limit_year:
        if cur.month not in parsed['months']:
            next_months = [m for m in parsed['months'] if m > cur.month]
            if next_months:
                cur = cur.replace(month=next_months[0], day=1, hour=0, minute=0)
            else:
                cur = cur.replace(year=cur.year + 1, month=parsed['months'][0], day=1, hour=0, minute=0)
            continue
        if not _day_matches(parsed, cur):
            cur = (cur + timedelta(days=1)).replace(hour=0, minute=0)
            continue
        if cur.hour not in parsed['hours']:
            next_hours = [h for h in parsed['hours'] if h > cur.hour]
            if next_hours:
                cur = cur.replace(hour=next_hours[0], minute=0)
            else:
                cur = (cur + timedelta(days=1)).replace(hour=0, minute=0)
            continue
        if cur.minute not in parsed['minutes']:
            next_mins = [m for m in parsed['minutes'] if m > cur.minute]
            if next_mins:
                cur = cur.replace(minute=next_mins[0])
            else:
                cur = (cur + timedelta(hours=1)).replace(minute=0)
            continue
        return cur.astimezone(timezone.utc)
    raise APIError('크론 표현식에 일치하는 다음 실행 시각을 찾을 수 없습니다.')


def next_occurrences(expr, count=3, *, tz_name=DEFAULT_TIMEZONE, after_dt=None):
    times = []
    cursor = after_dt or datetime.now(timezone.utc)
    for _ in range(count):
        nxt = next_run_after(expr, cursor, tz_name=tz_name)
        times.append(nxt.isoformat())
        cursor = nxt
    return times


def describe_cron(expr):
    """Short human-friendly Korean summary for common cron patterns."""
    raw = CRON_ALIASES.get((expr or '').strip().lower(), (expr or '').strip())
    parts = raw.split()
    if len(parts) != 5:
        return raw
    m, h, dom, mon, dow = parts
    if m.startswith('*/') and h == '*' and dom == '*' and mon == '*' and dow == '*':
        return f'{m[2:]}분마다'
    if m == '0' and h == '*' and dom == '*' and mon == '*' and dow == '*':
        return '매시간 정각'
    if m.isdigit() and h.isdigit() and dom == '*' and mon == '*':
        hhmm = f'{int(h):02d}:{int(m):02d}'
        if dow == '*':
            return f'매일 {hhmm}'
        if dow in ('1-5', 'mon-fri'):
            return f'평일 {hhmm}'
        if dow in ('0,6', '6,0', 'sat,sun'):
            return f'주말 {hhmm}'
        day_map = {'0': '일', '1': '월', '2': '화', '3': '수', '4': '목', '5': '금', '6': '토', '7': '일'}
        if dow in day_map:
            return f'매주 {day_map[dow]}요일 {hhmm}'
    return raw


class Automations:
    """Durable Cron scheduler that runs scheduled prompts as real chats/agent runs."""

    def __init__(self, router, *, poll_interval=15.0):
        self.router = router
        self.manager = router.manager
        self.store = router.store
        self.poll_interval = poll_interval
        self.stopping = threading.Event()
        self.wake = threading.Event()
        self.lock = threading.RLock()
        self.thread = threading.Thread(target=self._loop, name='agent-automations', daemon=True)
        self.thread.start()

    def close(self):
        self.stopping.set()
        self.wake.set()
        if self.thread.is_alive():
            self.thread.join(timeout=2.0)

    def _loop(self):
        while not self.stopping.is_set():
            try:
                self.tick()
            except Exception:
                pass
            self.wake.wait(self.poll_interval)
            self.wake.clear()

    def _serialize(self, row):
        item = dict(row)
        item['enabled'] = bool(item['enabled'])
        item['persistent'] = bool(item['persistent'])
        item['notify_webhook'] = bool(item['notify_webhook'])
        item['summary'] = describe_cron(item['cron_expr'])
        return item

    def listing(self):
        with self.store.connect() as db:
            rows = db.execute('SELECT * FROM automations ORDER BY created_at DESC LIMIT 200').fetchall()
            run_rows = db.execute('SELECT * FROM automation_runs ORDER BY started_at DESC LIMIT 50').fetchall()
        return {
            'automations': [self._serialize(r) for r in rows],
            'recent_runs': [dict(r) for r in run_rows],
            'presets': PRESETS,
            'timezones': TIMEZONES,
            'default_timezone': DEFAULT_TIMEZONE,
        }

    def get(self, automation_id):
        with self.store.connect() as db:
            row = db.execute('SELECT * FROM automations WHERE id=?', (automation_id,)).fetchone()
        if not row:
            raise APIError('자동화 작업을 찾을 수 없습니다.', 404)
        return self._serialize(row)

    def runs(self, automation_id, limit=30):
        self.get(automation_id)
        with self.store.connect() as db:
            rows = db.execute(
                'SELECT * FROM automation_runs WHERE automation_id=? ORDER BY started_at DESC LIMIT ?',
                (automation_id, limit),
            ).fetchall()
        return [dict(r) for r in rows]

    def save(self, body):
        if not isinstance(body, dict):
            raise APIError('자동화 설정 형식을 확인하세요.')
        auto_id = body.get('id')
        name = (body.get('name') or '').strip()
        prompt = (body.get('prompt') or '').strip()
        cron_expr = (body.get('cron_expr') or '').strip()
        tz_name = (body.get('timezone') or DEFAULT_TIMEZONE).strip() or DEFAULT_TIMEZONE
        mode = body.get('mode') or 'act'
        model = (body.get('model') or '').strip()
        effort = (body.get('reasoning_effort') or 'default').strip() or 'default'
        persistent = bool(body.get('persistent', False))
        enabled = bool(body.get('enabled', True))
        notify_webhook = bool(body.get('notify_webhook', True))
        project_id = body.get('project_id') or None
        raw_cost = body.get('max_cost_usd')

        if not 1 <= len(name) <= 120:
            raise APIError('자동화 이름은 1~120자로 입력하세요.')
        if not 1 <= len(prompt) <= 40_000:
            raise APIError('실행 프롬프트는 1~40000자로 입력하세요.')
        if mode not in ('act', 'plan'):
            raise APIError('작업 모드는 act 또는 plan이어야 합니다.')
        parsed = parse_cron(cron_expr)
        _resolve_tz(tz_name)
        if model:
            try:
                model = validate_model(model)
            except ValueError as exc:
                raise APIError(str(exc)) from None
        try:
            effort = validate_effort(effort, model or None)
        except ValueError as exc:
            raise APIError(str(exc)) from None
        if project_id:
            self.router.projects.get(project_id)
        max_cost = None
        if raw_cost not in (None, ''):
            try:
                max_cost = float(raw_cost)
            except (TypeError, ValueError):
                raise APIError('최대 비용 한도를 숫자로 입력하세요.') from None
            if not 0.01 <= max_cost <= 500.0:
                raise APIError('최대 비용 한도는 0.01~500 USD 사이로 입력하세요.')

        next_at = next_run_after(parsed['raw'], tz_name=tz_name).isoformat() if enabled else None
        stamp = now()
        with self.store.connect() as db:
            if auto_id:
                existing = db.execute('SELECT * FROM automations WHERE id=?', (auto_id,)).fetchone()
                if not existing:
                    raise APIError('수정할 자동화 작업을 찾을 수 없습니다.', 404)
                db.execute(
                    '''UPDATE automations
                       SET name=?, prompt=?, project_id=?, cron_expr=?, timezone=?, mode=?,
                           model=?, reasoning_effort=?, persistent=?, max_cost_usd=?,
                           enabled=?, notify_webhook=?, next_run_at=?, updated_at=?
                       WHERE id=?''',
                    (name, prompt, project_id, parsed['raw'], tz_name, mode,
                     model, effort, int(persistent), max_cost,
                     int(enabled), int(notify_webhook), next_at, stamp, auto_id),
                )
            else:
                auto_id = str(uuid4())
                db.execute(
                    '''INSERT INTO automations
                       (id, name, prompt, project_id, cron_expr, timezone, mode,
                        model, reasoning_effort, persistent, max_cost_usd,
                        enabled, notify_webhook, next_run_at, last_run_at, last_status,
                        last_chat_id, last_run_id, created_at, updated_at)
                       VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,NULL,'',NULL,NULL,?,?)''',
                    (auto_id, name, prompt, project_id, parsed['raw'], tz_name, mode,
                     model, effort, int(persistent), max_cost,
                     int(enabled), int(notify_webhook), next_at, stamp, stamp),
                )
        self.wake.set()
        return self.get(auto_id)

    def toggle(self, automation_id, enabled):
        if type(enabled) is not bool:
            raise APIError('활성화 여부는 true/false여야 합니다.')
        item = self.get(automation_id)
        next_at = next_run_after(item['cron_expr'], tz_name=item['timezone']).isoformat() if enabled else None
        with self.store.connect() as db:
            db.execute(
                'UPDATE automations SET enabled=?, next_run_at=?, updated_at=? WHERE id=?',
                (int(enabled), next_at, now(), automation_id),
            )
        self.wake.set()
        return self.get(automation_id)

    def delete(self, automation_id):
        with self.store.connect() as db:
            deleted = db.execute('DELETE FROM automations WHERE id=?', (automation_id,)).rowcount
            db.execute('DELETE FROM automation_runs WHERE automation_id=?', (automation_id,))
        if not deleted:
            raise APIError('자동화 작업을 찾을 수 없습니다.', 404)
        return {'ok': True, 'id': automation_id}

    def tick(self, *, current_dt=None):
        """Check for due automations and trigger them safely (non-overlapping)."""
        utc_now = current_dt or datetime.now(timezone.utc)
        now_iso = utc_now.isoformat()
        due = []
        with self.lock:
            with self.store.connect() as db:
                db.execute('BEGIN IMMEDIATE')
                rows = db.execute(
                    'SELECT * FROM automations WHERE enabled=1 AND next_run_at IS NOT NULL AND next_run_at<=?',
                    (now_iso,),
                ).fetchall()
                for row in rows:
                    next_at = next_run_after(row['cron_expr'], utc_now, tz_name=row['timezone']).isoformat()
                    db.execute(
                        'UPDATE automations SET next_run_at=?, updated_at=? WHERE id=?',
                        (next_at, now_iso, row['id']),
                    )
                    due.append(self._serialize(row))
        triggered = []
        for item in due:
            try:
                triggered.append(self.trigger(item['id'], trigger_kind='schedule'))
            except Exception as exc:
                self._record_failed_launch(item['id'], 'schedule', getattr(exc, 'message', str(exc)))
        return triggered

    def _record_failed_launch(self, automation_id, trigger_kind, error_message):
        stamp = now()
        run_log_id = str(uuid4())
        with self.store.connect() as db:
            db.execute(
                '''INSERT INTO automation_runs(id, automation_id, chat_id, run_id, status, trigger, error, started_at, finished_at)
                   VALUES(?,?,NULL,NULL,'failed',?,?,?,?)''',
                (run_log_id, automation_id, trigger_kind, str(error_message)[:500], stamp, stamp),
            )
            db.execute(
                'UPDATE automations SET last_run_at=?, last_status=?, updated_at=? WHERE id=?',
                (stamp, 'failed', stamp, automation_id),
            )

    def trigger(self, automation_id, *, trigger_kind='manual'):
        """Launch an automation immediately as a real chat + agent run."""
        item = self.get(automation_id)
        settings = self.manager.server.settings.load()
        selected_model = item['model'] or settings['model']
        effort = item['reasoning_effort']
        if effort == 'default':
            effort = settings.get('reasoning_by_model', {}).get(selected_model, 'default')
        stamp = now()
        chat_id = str(uuid4())
        user_id = str(uuid4())
        answer_id = str(uuid4())
        title_ts = datetime.now().strftime('%m/%d %H:%M')
        chat = {
            'id': chat_id,
            'title': f"[자동화] {item['name']} ({title_ts})"[:120],
            'model': selected_model,
            'reasoning_effort': effort,
            'run_mode': 'act' if item['persistent'] else item['mode'],
            'shared': True,
            'concepts': ['automation'],
            'messages': [
                {'id': user_id, 'role': 'user', 'content': item['prompt'], 'status': 'complete'},
                {'id': answer_id, 'role': 'assistant', 'content': '', 'status': 'pending'},
            ],
        }
        with self.manager.server.state_lock:
            saved_chat, _ = self.manager.server.vault.save(chat)
            if item['project_id']:
                self.router.projects.for_chat(item['project_id'], chat_id, saved_chat['title'])

        payload = {
            'chat_id': chat_id,
            'answer_id': answer_id,
            'revision': saved_chat['revision'],
            'project_id': item['project_id'],
            'mode': 'act' if item['persistent'] else item['mode'],
            'use_knowledge': True,
            'unattended': True,
            'automation_id': automation_id,
        }
        if item['persistent']:
            p_opts = {'enabled': True}
            if item['max_cost_usd'] is not None:
                p_opts['max_cost_usd'] = item['max_cost_usd']
            payload['persistent'] = p_opts
        elif item['max_cost_usd'] is not None:
            payload['max_cost_usd'] = item['max_cost_usd']

        try:
            run_public = self.manager.create(payload)
        except Exception as exc:
            self._record_failed_launch(automation_id, trigger_kind, getattr(exc, 'message', str(exc)))
            raise

        run_log_id = str(uuid4())
        with self.store.connect() as db:
            db.execute(
                '''INSERT INTO automation_runs(id, automation_id, chat_id, run_id, status, trigger, error, started_at, finished_at)
                   VALUES(?,?,?,?,'running',?,'',?,NULL)''',
                (run_log_id, automation_id, chat_id, run_public['id'], trigger_kind, stamp),
            )
            db.execute(
                '''UPDATE automations
                   SET last_run_at=?, last_status='running', last_chat_id=?, last_run_id=?, updated_at=?
                   WHERE id=?''',
                (stamp, chat_id, run_public['id'], stamp, automation_id),
            )
        return {
            'ok': True,
            'automation_id': automation_id,
            'run_log_id': run_log_id,
            'chat_id': chat_id,
            'run_id': run_public['id'],
            'status': run_public['status'],
        }

    def on_run_transition(self, run_id, status):
        """Sync terminal run status back to automation_runs and automations."""
        if status not in ('completed', 'failed', 'cancelled', 'recovery_required', 'budget_exhausted'):
            return
        stamp = now()
        with self.store.connect() as db:
            row = db.execute(
                'SELECT id, automation_id FROM automation_runs WHERE run_id=?',
                (run_id,),
            ).fetchone()
            if not row:
                return
            db.execute(
                'UPDATE automation_runs SET status=?, finished_at=? WHERE id=?',
                (status, stamp, row['id']),
            )
            db.execute(
                'UPDATE automations SET last_status=?, updated_at=? WHERE id=? AND last_run_id=?',
                (status, stamp, row['automation_id'], run_id),
            )
