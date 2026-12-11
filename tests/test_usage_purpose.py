"""Global usage purpose migration and historical period selection."""
from datetime import datetime, timezone
import sqlite3
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import account


class UsagePurposeTests(unittest.TestCase):
    def test_purpose_migrates_old_receipts_and_preserves_period_totals(self):
        with TemporaryDirectory() as directory:
            ledger = account.UsageLedger(directory)
            with sqlite3.connect(ledger.path) as db:
                db.execute("CREATE TABLE receipts (id TEXT PRIMARY KEY, recorded_at TEXT, model TEXT, "
                           "input_tokens INTEGER, output_tokens INTEGER, total_tokens INTEGER)")
                db.execute("INSERT INTO receipts VALUES ('old','2026-11-30T23:59:59+00:00','gpt-test',8,2,10)")
            now = datetime(2026, 12, 1, tzinfo=timezone.utc)
            usage = {"input_tokens": 5, "output_tokens": 2, "total_tokens": 7}
            with patch.object(account, "utc_now", return_value=now):
                ledger.record("new", "gpt-test", usage, "tool_loop.continuation")
                ledger.record("job", "gpt-test", usage, "memory_organization")
                ledger.record("embed", "text-embedding-3-small", usage, "embeddings")
                ledger.record("new", "gpt-test", usage, "other")
                current = ledger.summary()
                previous = ledger.summary("previous")
            self.assertEqual((current["total_tokens"], current["requests"]), (21, 3))
            self.assertEqual(current["by_model"][0]["requests"], 2)
            purposes = {row["purpose"]:row for row in current["by_purpose"]}
            self.assertEqual(purposes["chat"]["output_tokens"], 2)
            self.assertTrue(purposes["memory_organization"]["background"])
            self.assertTrue(purposes["embeddings"]["background"])
            self.assertEqual(previous["by_purpose"][0]["purpose"], "unclassified")
            self.assertEqual(previous["total_tokens"], 10)
