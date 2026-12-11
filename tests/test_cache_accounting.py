"""Provider cache details stay attached to receipts and usage breakdowns."""
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from account import UsageLedger
from agent.anthropic import usage_for
from provider import terminal, token_usage


class CacheAccountingTests(unittest.TestCase):
    def test_openai_preserves_cache_count_without_other_provider_fields(self):
        result = terminal({'status': 'completed', 'usage': {
            'input_tokens': 10, 'output_tokens': 5, 'total_tokens': 15,
            'input_tokens_details': {'cached_tokens': 8, 'unrecognized': 4},
        }})
        self.assertEqual(result['usage']['input_tokens_details'], {'cached_tokens': 8})
        for invalid in (True, -1, 11):
            self.assertNotIn('input_tokens_details', token_usage({
                'input_tokens': 10, 'input_tokens_details': {'cached_tokens': invalid},
            }))

    def test_cache_rates_sum_only_provider_measured_input(self):
        with TemporaryDirectory() as temp:
            ledger = UsageLedger(Path(temp))
            openai = {'input_tokens': 10, 'output_tokens': 5, 'total_tokens': 15,
                      'input_tokens_details': {'cached_tokens': 8}}
            claude = usage_for({'input_tokens': 5, 'cache_read_input_tokens': 20,
                                'cache_creation_input_tokens': 15, 'output_tokens': 6})
            self.assertEqual(claude['input_tokens'], 40)
            ledger.record('openai', 'gpt-test', openai, 'tool_loop')
            ledger.record('claude', 'claude-test', claude, 'compaction')
            ledger.record('old', 'gpt-test', {'input_tokens': 10, 'output_tokens': 5, 'total_tokens': 15})
            result = ledger.summary()
            self.assertEqual(result['input_tokens'], 60)
            self.assertEqual(result['cache_measured_input_tokens'], 50)
            self.assertEqual(result['cached_input_tokens'], 28)
            self.assertEqual(result['cache_creation_input_tokens'], 15)
            rows = {row['purpose']: row for row in result['by_purpose']}
            self.assertEqual(rows['unclassified']['cache_measured_input_tokens'], 0)
            self.assertEqual(rows['compaction']['cache_creation_input_tokens'], 15)
