from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from provider import APIError

from agent.files import Files
from agent.repository_rules import load
from agent.search import glob_files, search_files
from agent.store import RunStore
from agent.tools import ToolRouter
from agent.workspaces import Workspaces
from knowledge import KnowledgeVault


class HarnessToolsTests(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        data = Path(temporary.name) / 'data'
        self.store = RunStore(data)
        self.projects = Workspaces(self.store, data, data.parent / 'app')
        project = self.projects.create()
        self.project = project['id']
        self.root = Path(project['root'])
        self.files = Files(self.store, self.projects)
        self.cancelled = lambda: False

    def put(self, path, text):
        target = self.root / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding='utf-8')

    def test_search_and_glob_exclude_secret_files_and_symlinks(self):
        self.put('a.py', 'before\nneedle\nafter\n')
        self.put('sub/c.py', 'needle')
        self.put('sub/.env/creds.py', 'needle')
        self.put('.git/ignored.py', 'needle')
        self.put('ignored.pem', 'needle')
        try:
            (self.root / 'alias.py').symlink_to(self.root / 'ignored.pem')
        except OSError:
            pass
        result = glob_files(self.files, self.project, path='.', glob='**/*.py', limit=6, cancelled=self.cancelled)
        self.assertEqual(result['paths'], ['a.py', 'sub/c.py'])
        with patch('agent.search.shutil.which', return_value=None):
            result = search_files(self.files, self.project, path='.', glob='**/*.py', pattern='n[e]+dle',
                                  context=1, limit=1, cancelled=self.cancelled)
        self.assertEqual(result['matches'], [
            {'path': 'a.py', 'line': 2, 'start_line': 1, 'lines': ['before', 'needle', 'after']},
        ])
        self.assertTrue(result['truncated'])
        result = search_files(self.files, self.project, path='.', glob='*.py', pattern='needle',
                              context=1, limit=3, cancelled=self.cancelled)
        self.assertEqual([m['path'] for m in result['matches']], ['a.py', 'sub/c.py'])

    def test_closest_rules_and_same_batch_mutation(self):
        self.put('AGENTS.md', 'root')
        self.put('CLAUDE.md', 'shared')
        self.put('src/AGENTS.md', 'nested')
        self.assertEqual(
            [r['path'] for r in load(self.files, self.project, 'src/a.txt')],
            ['CLAUDE.md', 'src/AGENTS.md'],
        )
        data = self.root.parents[1]
        router = ToolRouter(SimpleNamespace(store=self.store, server=SimpleNamespace(vault=KnowledgeVault(data))),
                            data, data.parent / 'app')
        self.addCleanup(router.close)
        run, _ = self.store.create('chat', 'answer', 'request', {'model': 'model', 'reasoning_effort': ''}, [], self.project)
        self.assertIn('root', router.context(run))
        run['step'] = 1
        args = {'path': 'src/a.txt', 'content': 'saved', 'expected_hash': None}
        for _ in range(2):
            self.assertEqual(router.execute('write_file', args, run, self.cancelled)['status'], 'blocked')
        self.assertFalse((self.root / 'src/a.txt').exists())
        run['step'] = 2
        router.execute('write_file', args, run, self.cancelled)
        self.assertEqual((self.root / 'src/a.txt').read_text(), 'saved')
        steps = [{'title': 'Save the file', 'status': 'completed'}]
        router.execute('update_plan', {'steps': steps}, run, self.cancelled)
        public = self.store.public(run['id'])
        self.assertEqual(public['plan'], steps)
        self.assertEqual([r['path'] for r in public['repository_rules']], ['CLAUDE.md', 'AGENTS.md', 'src/AGENTS.md'])

    def test_small_core_and_stable_persisted_tool_groups(self):
        data = self.root.parents[1]
        router = ToolRouter(SimpleNamespace(store=self.store, server=SimpleNamespace(vault=KnowledgeVault(data))),
                            data, data.parent / 'app')
        self.addCleanup(router.close)
        run, _ = self.store.create('chat', 'answer', 'request', {'model': 'model'}, [], self.project)
        core = router.schemas(run)
        names = [tool['name'] for tool in core]
        self.assertIn('finish_answer', names)
        self.assertIn('write_file', names)
        self.assertNotIn('git_status', names)
        self.assertNotIn('github_read_pr', names)
        catalog = next(tool for tool in core if tool['name'] == 'load_tools')
        self.assertNotIn('github', catalog['parameters']['properties']['groups']['items']['enum'])
        with self.assertRaises(APIError):
            router.execute('load_tools', {'groups': ['github']}, run, self.cancelled)
        router.execute('load_tools', {'groups': ['web', 'git']}, run, self.cancelled)
        with self.assertRaises(APIError):
            router.execute('git_status', {}, run, self.cancelled)
        reloaded = self.store.get(run['id'])
        self.assertEqual(reloaded['config']['tool_groups'], ['git', 'web'])
        self.assertIn('git_status', [tool['name'] for tool in router.schemas(reloaded)])
        self.assertEqual(router.schemas(run), router.schemas(reloaded))
        with patch.object(router.github, 'token', return_value='disposable-fixture'):
            router.execute('load_tools', {'groups': ['github']}, run, self.cancelled)
            self.assertIn('github_read_pr', [tool['name'] for tool in router.schemas(run)])
        self.assertNotIn('github_read_pr', [tool['name'] for tool in router.schemas(run)])
        with patch.object(router.github, 'token', side_effect=APIError('Credential unavailable')):
            self.assertNotIn('github_read_pr', [tool['name'] for tool in router.schemas(run)])
