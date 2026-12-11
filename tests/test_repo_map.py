"""Repository maps rank definitions, honor the budget and reuse unchanged scans."""
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch
import unittest

from agent.repo_map import RepoMap, estimate, parse_source


class RepoMapTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.index = RepoMap(SimpleNamespace(get=lambda _: {'root':str(self.root),'config':{'repo_map_tokens':128}}))
        (self.root/'.git').mkdir()

    def test_symbols_use_reference_graph_prompts_and_changed_files(self):
        (self.root/'calculator.py').write_text('def triangular(number):\n    return number * (number + 1) // 2\n')
        (self.root/'start.py').write_text('from calculator import triangular\n\ndef run():\n    return triangular(4)\n')
        (self.root/'unrelated.py').write_text('def other():\n    return 0\n')
        with patch('agent.repo_map.parse_source', wraps=parse_source) as parse:
            first = self.index.render('p', 'Use triangular', ['calculator.py'])
            second = self.index.render('p', 'Use triangular', ['calculator.py'])
            self.assertEqual(parse.call_count,3)
            self.assertEqual(first,second)
            self.assertTrue(first['map'].startswith('calculator.py\n'))
            self.assertIn('triangular(number)',first['map'])
            (self.root/'calculator.py').write_text('def triangular_clean(number):\n    return number\n')
            third = self.index.render('p', 'Use triangular_clean', ['calculator.py'])
            self.assertEqual(parse.call_count,4)
            self.assertIn('triangular_clean(number)',third['map'])
            self.assertNotIn('triangular(number)',third['map'])

    def test_budget_and_secret_exclusions(self):
        for n in range(45):
            (self.root/f'file{n}.py').write_text(f'def operation_{n}(first, second, third):\n    pass\n')
        (self.root/'.env.py').write_text('def secret_initializer(): pass\n')
        (self.root/'.git'/'private.py').write_text('def hidden_git_name(): pass\n')
        for _ in range(2):
            result = self.index.render('p','operation_44',['file44.py'])
            self.assertLessEqual(estimate(result['map']),128)
            self.assertIn('operation_44',result['map'])
            self.assertNotIn('secret_initializer',result['map'])
            self.assertNotIn('hidden_git_name',result['map'])
