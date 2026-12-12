import json
from pathlib import Path
from subprocess import TimeoutExpired
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from agent.editor import INSPECT
from agent.store import RunStore
from agent.tools import ToolRouter
from knowledge import KnowledgeVault
from provider import APIError
from runtime_paths import bundled_ruff


class EditorTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        data = root / 'data'
        self.router = ToolRouter(SimpleNamespace(store=RunStore(data),server=SimpleNamespace(vault=KnowledgeVault(data))),data,root/'app')
        self.addCleanup(self.router.close)
        self.project = self.router.projects.create('Editor fixture')['id']
        self.editor = self.router.editor

    def run_editor(self, action, path, content):
        return self.editor.execute(action, dict(project_id=self.project,path=path,content=content))

    def test_builtin_python_and_json_check_editor_snapshot_without_writing(self):
        saved = self.router.files.write(self.project, 'fixture.py', 'print(1)\n')
        result = self.run_editor('check', 'fixture.py', 'print(1)\nif True print(2)\n')
        self.assertIn('Python compile', result['checkers'])
        error = result['diagnostics'][0]
        self.assertEqual((error['line'], error['severity'], error['checker']), (2, 'error', 'Python compile'))
        self.assertGreater(error['column'], 1)
        data = self.run_editor('check', 'fixture.json', '{\n"count": ] }')
        self.assertEqual(data['checkers'], ['JSON parse'])
        self.assertEqual((data['diagnostics'][0]['line'],data['diagnostics'][0]['column']), (2, 10))
        self.assertEqual(self.router.files.read(self.project,'fixture.py')['content_hash'],saved['content_hash'])
        self.assertEqual(self.router.processes.list(self.project), [])

    def test_diff_reads_current_version_and_reports_a_missing_file(self):
        first = self.router.files.write(self.project,'fixture.py','first\n')
        current = self.router.files.write(self.project,'fixture.py','disk\n',first['content_hash'])
        result = self.run_editor('compare','fixture.py','draft\n')
        self.assertEqual(result['disk']['content_hash'],current['content_hash'])
        self.assertIn('-disk\n+draft\n',result['diff'])
        self.assertIsNone(self.run_editor('compare','new.py','draft')['disk'])

    def test_selected_backend_and_formatter_stdin(self):
        self.router.projects.configure(self.project, {'backend':'sandbox'})
        backend = self.router.backends.sandbox
        output = json.dumps({'tools':{'ruff':'/usr/bin/ruff'},'diagnostics':[]}).encode()
        with patch('agent.editor.bundled_ruff',return_value=None), \
             patch.object(backend,'capture',side_effect=[(0,output,b''),(0,b'x = 1\n',b'')]) as capture:
            result = self.run_editor('format','fixture.py','x=1')
        commands = capture.call_args_list
        self.assertEqual(commands[0].args[1][:5], ['python3','-I','-c',INSPECT,''])
        self.assertEqual(commands[1].args[1], ['/usr/bin/ruff','format','--isolated','--stdin-filename','editor.py','-'])
        self.assertTrue(all(call.args[0] == self.project and call.args[2] == b'x=1' and 0 < call.kwargs['timeout'] <= 5 for call in commands))
        self.assertEqual(result['content'], 'x = 1\n')
        self.assertIn('+x = 1\n',result['diff'])
        with self.assertRaisesRegex(APIError,'파일을 찾을 수 없습니다.'):
            self.router.files.read(self.project,'fixture.py')

    def test_format_in_each_backend_uses_the_bundled_host_ruff(self):
        original = 'value=[1,2]'
        expected = 'value = [1, 2]\n'
        for backend_name in ('local','sandbox','container'):
            with self.subTest(backend=backend_name):
                self.router.projects.configure(self.project, {'backend':backend_name})
                local = self.router.backends.local
                with patch('agent.editor.bundled_ruff',return_value='/service/bin/ruff'), \
                     patch.object(local,'capture',return_value=(0,expected.encode(),b'')) as capture:
                    result = self.run_editor('format','fixture.py',original)
                self.assertEqual(result['content'],expected)
                self.assertIn('-value=[1,2]\n',result['diff'])
                capture.assert_called_once()
                project,argv,source = capture.call_args.args
                self.assertEqual(project,self.project)
                self.assertEqual(source,original.encode())
                self.assertEqual(argv,['/service/bin/ruff','format','--isolated','--no-cache',
                                       '--stdin-filename','editor.py','-'])
                self.assertLessEqual(capture.call_args.kwargs['timeout'],5)

    @unittest.skipUnless(bundled_ruff(),'Ruff is not installed in the test environment')
    def test_installed_ruff_formats_without_available_project_backend(self):
        self.router.projects.configure(self.project, {'backend':'container'})
        saved = self.router.files.write(self.project,'fixture.py','x=0\n')
        with patch.object(self.router.backends.container,'capture',
                          side_effect=AssertionError('The formatter must use the host')):
            result = self.run_editor('format','fixture.py','x=[1,2]')
        self.assertEqual(result['content'],'x = [1, 2]\n')
        self.assertEqual(self.router.files.read(self.project,'fixture.py')['content_hash'],saved['content_hash'])

    def test_checker_timeout_and_project_command_policy(self):
        backend = self.router.backends.local
        with self.assertRaises(TimeoutExpired):
            backend.capture(self.project,[sys.executable,'-c','import time; time.sleep(15)'],timeout=.08)
        with patch.object(backend,'capture',side_effect=TimeoutExpired(['python'],5)):
            with self.assertRaises(APIError) as timed_out:
                self.run_editor('check','fixture.py','pass')
        self.assertEqual(timed_out.exception.status,504)
        self.router.projects.configure(self.project, {'commands':False})
        with self.assertRaises(APIError) as blocked:
            self.run_editor('check','fixture.py','pass')
        self.assertEqual(blocked.exception.status,403)
        with patch('agent.editor.bundled_ruff',return_value='/service/bin/ruff'):
            with self.assertRaises(APIError) as format_blocked:
                self.run_editor('format','fixture.py','x=1')
        self.assertEqual(format_blocked.exception.status,403)
