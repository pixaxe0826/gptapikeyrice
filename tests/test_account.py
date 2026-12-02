"""Offline account read APIs: no paid inference, credentials or billing calls."""
from datetime import datetime, timezone
import json
from pathlib import Path
import sys
import tempfile
import os
import unittest
from unittest.mock import Mock, patch
from urllib import request, error
import io

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import account
import provider


def page(*rows, more=False, cursor=None):
    return {"data": [{"results": list(rows)}], "has_more": more, "next_page": cursor}


class AccountTests(unittest.TestCase):
    def store(self):
        store = Mock()
        store.load.return_value = "sk-DISPOSABLE-MOCK-ACCOUNT-KEY"
        store.path.exists.return_value = True
        return store

    def test_live_model_list_deduplicates_keeps_unknown_and_finetuned_omits_retired(self):
        service = account.AccountService()
        value = {"data": [{"id":"gpt-6-luna"}, {"id":"gpt-6-luna"}, {"id":"future-text-9"},
                           {"id":"ft:gpt-4.1:org:custom:abc"}, {"id":"text-embedding-3-small"},
                           {"id":"old", "shutdown_date":"2020-01-01"}, {"id":"https://evil.invalid"}]}
        with patch.object(account, "openai_get", return_value=value) as api:
            data = service.models(self.store())
            self.assertEqual(len(data["models"]), 4)
            self.assertIn({"id":"future-text-9"}, data["models"])
            service.models(self.store())
            self.assertEqual(api.call_count, 1)
            service.models(self.store(), refresh=True)
            self.assertEqual(api.call_count, 2)

    def test_model_refresh_error_never_returns_old_success_or_static_suggestions(self):
        service = account.AccountService()
        with patch.object(account, "openai_get", return_value={"data":[{"id":"only-account-model"}]}):
            service.models(self.store())
        with patch.object(account, "openai_get", side_effect=provider.APIError("denied", 403)):
            with self.assertRaises(provider.APIError): service.models(self.store(), True)
        self.assertIsNone(service.model_cache)

    def test_admin_missing_does_not_call_inference_or_account_api(self):
        store = self.store(); store.path.exists.return_value = False
        with patch.object(account, "openai_get") as api:
            value = account.AccountService().organization(store)
        self.assertEqual(value["status"], "admin_required")
        self.assertIsNone(value["costs"]); api.assert_not_called(); store.load.assert_not_called()

    def test_organization_totals_paginate_and_sum_decimal_costs(self):
        def get(key, path, params):
            self.assertEqual(params["bucket_width"], "1d")
            if "usage" in path:
                return page({"input_tokens":11,"output_tokens":7,"num_model_requests":2})
            return page({"amount":{"value":0.2 if "page" in params else 0.1,"currency":"usd"}},
                        more="page" not in params, cursor="next" if "page" not in params else None)
        with patch.object(account, "openai_get", side_effect=get) as api:
            service = account.AccountService()
            value = service.organization(self.store())
            self.assertEqual(value["costs"], {"usd":"0.3"})
            self.assertEqual(value["usage"]["total_tokens"], 18)
            self.assertEqual(value["usage"]["requests"], 2)
            service.organization(self.store())
            self.assertEqual(api.call_count, 3)

    def test_permission_errors_are_unknown_and_do_not_hide_other_reports(self):
        def get(key, path, params):
            if "usage" in path: raise provider.APIError("permission needed",403)
            return page({"amount":{"value":1.5,"currency":"usd"}})
        with patch.object(account, "openai_get", side_effect=get):
            value = account.AccountService().organization(self.store())
        self.assertIsNone(value["usage"]); self.assertEqual(value["costs"], {"usd":"1.5"})
        self.assertEqual(value["usage_error"], "permission needed")

    def test_incomplete_or_cyclic_pagination_never_reports_partial_total(self):
        bad = page({"amount":{"value":3,"currency":"usd"}}, more=True, cursor="same")
        with patch.object(account, "openai_get", side_effect=lambda k,p,q: page() if "usage" in p else bad):
            data = account.AccountService().organization(self.store())
        self.assertIsNone(data["costs"]); self.assertTrue(data["costs_error"])
        with patch.object(account, "openai_get", return_value={"data":[]}):
            with self.assertRaises(provider.APIError): list(account.results("key", "/organization/costs", {}))

    def test_month_window_is_utc_and_cache_does_not_cross_month(self):
        first = datetime(2026, 10, 31, 23, 59, 59, tzinfo=timezone.utc)
        second = datetime(2026, 11, 1, 0, 0, 1, tzinfo=timezone.utc)
        with patch.object(account, "utc_now", return_value=first), patch.object(account, "openai_get", return_value=page()) as api:
            service = account.AccountService(); service.organization(self.store())
            self.assertEqual(api.call_args.args[2]["start_time"], int(first.replace(day=1,hour=0,minute=0,second=0).timestamp()))
            with patch.object(account, "utc_now", return_value=second): service.organization(self.store())
            self.assertEqual(api.call_count, 4)

    def test_local_receipts_persist_deduplicate_and_do_not_count_missing_usage(self):
        with tempfile.TemporaryDirectory(dir=os.environ.get("GPT_TEST_TMP")) as directory:
            ledger = account.UsageLedger(directory)
            usage = {"input_tokens":11,"output_tokens":3,"total_tokens":14}
            ledger.record("request-one","model",usage); ledger.record("request-one","model",usage)
            ledger.record("unknown-usage","model",{})
            self.assertEqual(account.UsageLedger(directory).summary()["total_tokens"], 14)
            self.assertEqual(ledger.summary()["requests"], 1)
            self.assertNotIn("sk-", ledger.path.read_bytes().decode("latin1"))

    def test_read_transport_is_get_fixed_https_no_redirect_and_no_proxy(self):
        upstream = Mock(); upstream.read.return_value = b'{"data":[]}'
        upstream.__enter__ = Mock(return_value=upstream); upstream.__exit__ = Mock(return_value=False)
        with patch.object(request, "build_opener") as build:
            build.return_value.open.return_value = upstream
            provider.openai_get("sk-offline", "/models")
        req = build.return_value.open.call_args.args[0]
        self.assertEqual(req.full_url, "https://api.openai.com/v1/models"); self.assertEqual(req.get_method(), "GET")
        self.assertIsNone(req.data); self.assertEqual(build.call_args.args[0].proxies, {})
        self.assertIsNone(build.call_args.args[1].redirect_request(req,None,302,"",{},"https://evil.invalid"))
        with self.assertRaises(provider.APIError): provider.openai_get("sk-offline", "https://evil.invalid")

    def test_read_errors_never_echo_secret_or_provider_body(self):
        for status in (401,403,429,500,302):
            with self.subTest(status=status), patch.object(request,"build_opener") as build:
                build.return_value.open.side_effect = error.HTTPError("url",status,"sk-private",{},io.BytesIO(b"sk-private"))
                with self.assertRaises(provider.APIError) as raised: provider.openai_get("sk-private","/models")
                self.assertNotIn("sk-private",raised.exception.message)
