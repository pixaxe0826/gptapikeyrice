"""Live model discovery, optional organization reports, and local token receipts."""
from copy import deepcopy
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path
import sqlite3
import threading
import time
from config import provider_for, validate_model
from provider import APIError, cache_counts, openai_get


def utc_now():
    return datetime.now(timezone.utc)


def month_window(now):
    return int(now.replace(day=1, hour=0, minute=0, second=0, microsecond=0).timestamp()), int(now.timestamp())


def count(value):
    if type(value) is not int or value < 0:
        raise APIError("OpenAI 사용량 집계 형식이 올바르지 않습니다.", 502)
    return value


def results(key, path, params):
    """Never return a truncated page as a complete total."""
    seen = set()
    for _ in range(100):
        page = openai_get(key, path, params)
        buckets = page.get("data")
        if not isinstance(buckets, list):
            raise APIError("OpenAI 집계 결과를 읽지 못했습니다.", 502)
        for bucket in buckets:
            if not isinstance(bucket, dict) or not isinstance(bucket.get("results"), list):
                raise APIError("OpenAI 집계 결과를 읽지 못했습니다.", 502)
            for result in bucket["results"]:
                if not isinstance(result, dict):
                    raise APIError("OpenAI 집계 결과를 읽지 못했습니다.", 502)
                yield result
        if page.get("has_more") is False:
            return
        cursor = page.get("next_page")
        if not isinstance(cursor, str) or not cursor or len(cursor) > 2048 or cursor in seen:
            raise APIError("OpenAI 집계의 다음 페이지를 읽지 못했습니다.", 502)
        seen.add(cursor)
        params = dict(params, page=cursor)
    raise APIError("OpenAI 집계가 너무 큽니다. 공식 사용량 화면을 확인하세요.", 502)


class AccountService:
    """Five-minute memory cache. Key replacement/deletion invalidates it under lock."""
    def __init__(self):
        self.model_lock = threading.RLock()
        self.org_lock = threading.RLock()
        self.model_cache = None
        self.org_cache = None

    def models(self, store, refresh=False):
        with self.model_lock:
            if not refresh and self.model_cache and time.monotonic() - self.model_cache[0] < 300:
                return deepcopy(self.model_cache[1])
            self.model_cache = None
            data = openai_get(store.load(), "/models")
            if not isinstance(data.get("data"), list):
                raise APIError("OpenAI 모델 목록을 읽지 못했습니다.", 502)
            models, today = {}, utc_now().date().isoformat()
            for item in data["data"]:
                try:
                    model = validate_model(item["id"])
                except (ValueError, TypeError, KeyError):
                    continue
                shutdown = item.get("shutdown_date")
                if isinstance(shutdown, str) and shutdown <= today:
                    continue
                models[model] = {"id": model}
            value = {"models": sorted(models.values(), key=lambda m: m["id"].lower()),
                     "fetched_at": utc_now().isoformat()}
            self.model_cache = time.monotonic(), value
            return deepcopy(value)

    def organization(self, store, refresh=False):
        with self.org_lock:
            now = utc_now()
            period = now.strftime("%Y-%m")
            if not store.path.exists():
                self.org_cache = None
                return {"status": "admin_required", "period": period, "usage": None, "costs": None}
            if (not refresh and self.org_cache and self.org_cache[1]["period"] == period
                    and time.monotonic() - self.org_cache[0] < 300):
                return deepcopy(self.org_cache[1])
            self.org_cache = None
            value = {"status": "ok", "period": period, "usage": None, "costs": None,
                     "usage_error": None, "costs_error": None, "fetched_at": now.isoformat()}
            try:
                key = store.load()
            except APIError as exc:
                value.update(status="error", usage_error=exc.message, costs_error=exc.message)
                return value
            start, end = month_window(now)
            params = {"start_time": start, "end_time": end, "bucket_width": "1d", "limit": 31}
            try:
                usage = {"input_tokens": 0, "output_tokens": 0, "requests": 0}
                for row in results(key, "/organization/usage/completions", params):
                    usage["input_tokens"] += count(row.get("input_tokens"))
                    usage["output_tokens"] += count(row.get("output_tokens"))
                    usage["requests"] += count(row.get("num_model_requests"))
                usage["total_tokens"] = usage["input_tokens"] + usage["output_tokens"]
                value["usage"] = usage
            except APIError as exc:
                value["usage_error"] = exc.message
            try:
                costs = {}
                for row in results(key, "/organization/costs", params):
                    amount = row.get("amount")
                    if not isinstance(amount, dict):
                        raise APIError("OpenAI 비용 집계 형식이 올바르지 않습니다.", 502)
                    currency = amount.get("currency")
                    raw = amount.get("value")
                    if (not isinstance(currency, str) or len(currency) != 3 or not currency.isascii() or not currency.isalpha()
                            or type(raw) not in (int, float, str)):
                        raise APIError("OpenAI 비용 집계 형식이 올바르지 않습니다.", 502)
                    try:
                        number = Decimal(str(raw))
                        if not number.is_finite():
                            raise InvalidOperation()
                    except InvalidOperation:
                        raise APIError("OpenAI 비용 집계 형식이 올바르지 않습니다.", 502) from None
                    costs[currency.lower()] = costs.get(currency.lower(), Decimal(0)) + number
                value["costs"] = {currency: str(amount) for currency, amount in costs.items()}
            except APIError as exc:
                value["costs_error"] = exc.message
            if value["usage_error"] or value["costs_error"]:
                value["status"] = "error"
            self.org_cache = time.monotonic(), value
            return deepcopy(value)


USAGE_PURPOSES = {
    'chat', 'compaction', 'memory_organization', 'web_search',
    'verification', 'embeddings', 'persistent_eval', 'persistent_wrapup', 'other',
}
BACKGROUND_PURPOSES = {'compaction', 'memory_organization', 'embeddings', 'persistent_eval', 'persistent_wrapup'}
USAGE_COUNTERS = ('requests', 'input_tokens', 'output_tokens', 'total_tokens',
                  'cached_input_tokens', 'cache_creation_input_tokens', 'cache_measured_input_tokens')


class UsageLedger:
    """Provider-returned tokens only. No prompts, keys, prices or inferred balance."""
    def __init__(self, directory):
        self.path = Path(directory) / "usage.sqlite3"
        self.path.parent.mkdir(parents=True, exist_ok=True)

    @contextmanager
    def connect(self):
        db = sqlite3.connect(self.path, timeout=5)
        try:
            with db:
                db.execute("CREATE TABLE IF NOT EXISTS meta (name TEXT PRIMARY KEY, value TEXT NOT NULL)")
                db.execute("INSERT OR IGNORE INTO meta VALUES ('started_at', ?)", (utc_now().isoformat(),))
                db.execute("""CREATE TABLE IF NOT EXISTS receipts (
                    id TEXT PRIMARY KEY, recorded_at TEXT NOT NULL, model TEXT NOT NULL,
                    input_tokens INTEGER NOT NULL, output_tokens INTEGER NOT NULL, total_tokens INTEGER NOT NULL,
                    purpose TEXT NOT NULL DEFAULT 'unclassified',
                    cached_input_tokens INTEGER, cache_creation_input_tokens INTEGER)""")
                columns = {column[1] for column in db.execute("PRAGMA table_info(receipts)")}
                for name, definition in (
                    ('purpose', "TEXT NOT NULL DEFAULT 'unclassified'"),
                    ('cached_input_tokens', 'INTEGER'), ('cache_creation_input_tokens', 'INTEGER'),
                ):
                    if name not in columns:
                        db.execute(f"ALTER TABLE receipts ADD COLUMN {name} {definition}")
                yield db
        finally:
            db.close()

    def record(self, receipt_id, model, usage, purpose=None):
        if not all(name in usage for name in ("input_tokens", "output_tokens", "total_tokens")):
            return  # Missing usage is unknown, not a zero-token request.
        values = [count(usage[name]) for name in ("input_tokens", "output_tokens", "total_tokens")]
        if purpose is None:
            purpose = 'unclassified'
        else:
            purpose = purpose.split('.', 1)[0]
            if purpose == 'tool_loop':
                purpose = 'chat'
            if purpose not in USAGE_PURPOSES:
                purpose = 'other'
        reads, writes = cache_counts(usage)
        with self.connect() as db:
            db.execute("""INSERT OR IGNORE INTO receipts
                (id, recorded_at, model, input_tokens, output_tokens, total_tokens, purpose,
                 cached_input_tokens, cache_creation_input_tokens)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (receipt_id, utc_now().isoformat(), model, *values, purpose, reads, writes))

    def summary(self, period='current'):
        now = utc_now()
        current = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
        if period == 'previous':
            start = (current - timedelta(days=1)).replace(day=1)
            end = current
        elif period == 'current':
            start = current
            end = (current + timedelta(days=32)).replace(day=1)
        else:
            raise APIError('사용량 조회 기간을 확인하세요.')
        try:
            with self.connect() as db:
                started = db.execute("SELECT value FROM meta WHERE name='started_at'").fetchone()[0]
                rows = db.execute("""SELECT model, purpose, COUNT(*), SUM(input_tokens),
                      SUM(output_tokens), SUM(total_tokens), COALESCE(SUM(cached_input_tokens),0),
                      COALESCE(SUM(cache_creation_input_tokens),0),
                      SUM(CASE WHEN cached_input_tokens IS NULL THEN 0 ELSE input_tokens END) FROM receipts
                      WHERE recorded_at >= ? AND recorded_at < ? GROUP BY model, purpose""",
                      (start.isoformat(), end.isoformat())).fetchall()
                cost_rows = db.execute("""SELECT model, purpose, input_tokens, output_tokens,
                      cached_input_tokens, cache_creation_input_tokens FROM receipts
                      WHERE recorded_at >= ? AND recorded_at < ?""",
                      (start.isoformat(), end.isoformat())).fetchall()
        except sqlite3.Error:
            raise APIError("로컬 사용량 기록을 읽지 못했습니다.", 500) from None
        from agent.pricing import estimate_cost
        total = dict.fromkeys(USAGE_COUNTERS, 0)
        total['estimated_usd'] = 0.0
        models, purposes = {}, {}
        for model, purpose, *counts in rows:
            model_row = models.setdefault(model, dict(model=model, provider=provider_for(model), estimated_usd=0.0))
            purpose_row = purposes.setdefault(purpose, dict(purpose=purpose, background=purpose in BACKGROUND_PURPOSES, estimated_usd=0.0))
            for key, count in zip(USAGE_COUNTERS, counts):
                total[key] += count
                model_row[key] = model_row.get(key, 0) + count
                purpose_row[key] = purpose_row.get(key, 0) + count
        for model, purpose, in_tok, out_tok, c_read, c_write in cost_rows:
            u = {'input_tokens': in_tok, 'output_tokens': out_tok}
            if c_read is not None:
                u['cache_read_input_tokens'] = c_read
            if c_write is not None:
                u['cache_creation_input_tokens'] = c_write
            cost = estimate_cost(model, u)
            if cost is not None:
                total['estimated_usd'] = round(total['estimated_usd'] + cost, 6)
                if model in models:
                    models[model]['estimated_usd'] = round(models[model]['estimated_usd'] + cost, 6)
                if purpose in purposes:
                    purposes[purpose]['estimated_usd'] = round(purposes[purpose]['estimated_usd'] + cost, 6)
        return dict(total, period=start.strftime('%Y-%m'), started_at=started,
                    by_model=sorted(models.values(), key=lambda row: (-row['total_tokens'], row['model'])),
                    by_purpose=sorted(purposes.values(), key=lambda row: (-row['total_tokens'], row['purpose'])))
