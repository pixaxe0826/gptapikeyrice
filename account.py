"""Live model discovery, optional organization reports, and local token receipts."""
from copy import deepcopy
from contextlib import contextmanager
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path
import sqlite3
import threading
import time
from config import validate_model
from provider import APIError, openai_get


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
                    input_tokens INTEGER NOT NULL, output_tokens INTEGER NOT NULL, total_tokens INTEGER NOT NULL)""")
                yield db
        finally:
            db.close()

    def record(self, receipt_id, model, usage):
        if not all(name in usage for name in ("input_tokens", "output_tokens", "total_tokens")):
            return  # Missing usage is unknown, not a zero-token request.
        values = [count(usage[name]) for name in ("input_tokens", "output_tokens", "total_tokens")]
        with self.connect() as db:
            db.execute("INSERT OR IGNORE INTO receipts VALUES (?, ?, ?, ?, ?, ?)",
                       (receipt_id, utc_now().isoformat(), model, *values))

    def summary(self):
        now = utc_now()
        start, _ = month_window(now)
        since = datetime.fromtimestamp(start, timezone.utc).isoformat()
        try:
            with self.connect() as db:
                row = db.execute("""SELECT COUNT(*), COALESCE(SUM(input_tokens),0),
                    COALESCE(SUM(output_tokens),0), COALESCE(SUM(total_tokens),0)
                    FROM receipts WHERE recorded_at >= ?""", (since,)).fetchone()
                started = db.execute("SELECT value FROM meta WHERE name = 'started_at'").fetchone()[0]
                grouped=db.execute("SELECT model,COUNT(*),SUM(input_tokens),SUM(output_tokens),SUM(total_tokens) "
                    "FROM receipts WHERE recorded_at >= ? GROUP BY model ORDER BY SUM(total_tokens) DESC LIMIT 100",(since,)).fetchall()
            from config import provider_for
            by_model=[{'model':model,'provider':provider_for(model),'requests':requests,
                       'input_tokens':input_count,'output_tokens':output_count,'total_tokens':total}
                      for model,requests,input_count,output_count,total in grouped]
            return dict(zip(("requests", "input_tokens", "output_tokens", "total_tokens"), row),
                        period=now.strftime("%Y-%m"), started_at=started,by_model=by_model)
        except sqlite3.Error:
            raise APIError("로컬 사용량 기록을 읽지 못했습니다.", 500) from None
