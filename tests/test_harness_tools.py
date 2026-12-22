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

    def test_web_access_is_visible_without_tool_search_and_respects_internet_policy(self):
        from agent.anthropic import tools_for
        data = self.root.parents[1]
        router = ToolRouter(SimpleNamespace(store=self.store, server=SimpleNamespace(vault=KnowledgeVault(data))),
                            data, data.parent / 'app')
        self.addCleanup(router.close)
        web = {'fetch_url', 'web_search'}

        def definitions(model, mode, prompt, **settings):
            config = dict(model=model, mode=mode, prompt=prompt, **settings)
            tools = router.schemas({'project_id': self.project, 'config': config})
            if model.startswith('claude-'):
                tools = tools_for(tools)
            return {tool['name']: tool for tool in tools if 'name' in tool}

        for model in ('claude-opus-5-6', 'gpt-6.3-astra'):
            for mode in ('plan', 'act'):
                for prompt in ('인터넷 연결 안돼? 간단히 확인하고 알려줘.', '오늘 날씨는?', '다시 확인해 줘'):
                    with self.subTest(model=model, mode=mode, prompt=prompt):
                        tools = definitions(model, mode, prompt)
                        self.assertTrue(web <= tools.keys())
                        for name in web:
                            self.assertFalse(tools[name].get('defer_loading'))
                        if mode == 'plan':
                            self.assertNotIn('run_command', tools)
            restricted = definitions(model, 'act', '웹 검색', worker_policy={'internet': False})
            self.assertTrue(web.isdisjoint(restricted))

        self.assertTrue(web <= definitions('gpt-5.2', 'plan', '인터넷 연결 확인').keys())
        self.projects.configure(self.project, {'internet': False})
        for model in ('claude-opus-5-6', 'gpt-6.3-astra', 'gpt-5.2'):
            self.assertTrue(web.isdisjoint(definitions(model, 'act', '웹 검색')))

    def test_tool_definitions_are_selected_once_and_native_deferred(self):
        data = self.root.parents[1]
        router = ToolRouter(SimpleNamespace(store=self.store, server=SimpleNamespace(vault=KnowledgeVault(data))),
                            data, data.parent / 'app')
        self.addCleanup(router.close)
        run = {'config':{'model':'gpt-5.2','prompt':'Check Git diff'}, 'project_id':self.project}
        fallback = router.schemas(run)
        names = {tool['name'] for tool in fallback}
        self.assertIn('write_file', names)
        self.assertIn('git_status', names)
        self.assertNotIn('fetch_url', names)
        self.assertNotIn('load_tools', names)
        run['config']['prompt'] = 'Find sources on the web'
        self.assertIs(fallback, router.schemas(run))
        for model in ('gpt-6.2-sol', 'claude-sonnet-4-6'):
            with self.subTest(model=model), patch.object(router.github, 'token', return_value='disposable-fixture'):
                native = router.schemas({'config':{'model':model,'prompt':'Review this GitHub PR'}, 'project_id':self.project})
                marker = next(i for i, tool in enumerate(native) if tool['type']=='tool_search')
                self.assertTrue(all(tool['defer_loading'] for tool in native[marker+1:]))
                self.assertIn('github_read_pr', {tool['name'] for tool in native[marker+1:]})
