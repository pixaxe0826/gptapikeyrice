from http.client import HTTPConnection
from contextlib import redirect_stdout
from io import StringIO
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import threading
import time
import unittest
from unittest.mock import patch

from agent.headless import main as headless
from agent.store import TERMINAL
from app import ChatServer
from provider import APIError
from server_auth import ServerAuth


class HeadlessTests(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        data = Path(temporary.name) / 'data'
        self.password = 'disposable unit test password'
        ServerAuth(data).set_password(self.password)
        self.server = ChatServer(0, data, auth_required=True)
        self.addCleanup(self.server.server_close)
        self.router = self.server.agent.router
        self.router.organizer.set_enabled(False)
        self.project = self.router.projects.create('Headless')
        self.router.projects.configure(self.project['id'], {'evidence_level':'strict'})
        self.root = Path(self.project['root'])

    def wait(self, run_id):
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            if self.server.agent.store.get(run_id)['status'] in TERMINAL:
                return self.server.agent.result(run_id)
            time.sleep(.02)
        self.fail('Mocked run did not settle')

    def fake_model(self, calls):
        pending = iter(calls)

        def generate(history, config, tools, *args, **kwargs):
            index, (name, arguments) = next(pending)
            call = {'call_id': 'call_' + str(index), 'name': name, 'arguments': json.dumps(arguments),
                    'type': 'function_call'}
            return {'id': 'response_' + str(index), 'items': [call], 'calls': [call],
                    'usage': {'input_tokens': 1, 'output_tokens': 1, 'total_tokens': 2}, 'text': ''}
        self.server.agent.transport.generate = generate

    def test_unattended_denial_is_immediate_and_journaled(self):
        self.router.policy.save([{'decision': 'allow', 'tool': '*'}])
        self.router.projects.configure(self.project['id'], {
            'permission_rules': [{'tool': 'run_command', 'decision': 'ask', 'command': '*disposable*'}],
        })
        self.fake_model(enumerate([('run_command', {
            'argv': [sys.executable, '-c', "print('disposable')"], 'cwd': '.', 'timeout_seconds': 3,
            'background': False,
        })]))
        run = self.server.agent.create_headless({'project': self.project['id'], 'prompt': 'Run the check'})
        settled = self.wait(run['id'])
        self.assertEqual(settled['exit_status'], 1)
        self.assertEqual(settled['run']['approvals'], [])
        events = self.server.agent.store.events(run['id'])
        self.assertIn('approval.denied', [event['type'] for event in events])
        self.assertEqual(self.server.vault.get(run['chat_id'])['messages'][0]['content'], 'Run the check')

    def test_gate_rejects_failure_and_stale_success(self):
        self.router.projects.configure(self.project['id'], {
            'check_command': [sys.executable, '-c', "from pathlib import Path; assert Path('ok').read_text() == 'yes'"],
        })
        finish = ('finish_answer', {'sections': [{'text': 'Done', 'kind': 'unverified', 'evidence': []}]})
        self.fake_model(enumerate([
            finish, ('run_project_check', {}), finish,
            ('write_file', {'path': 'ok', 'expected_hash': None, 'content': 'yes'}),
            ('run_project_check', {}), ('write_file', {'path': 'new', 'expected_hash': None, 'content': 'changed'}),
            finish, ('run_project_check', {}), finish,
        ]))
        run = self.server.agent.create_headless({'project': self.project['root'], 'prompt': 'Make the check pass'})
        result = self.wait(run['id'])
        self.assertEqual(result['exit_status'], 0, result['run'])
        self.assertEqual({item['path'] for item in result['changed_files']}, {'ok', 'new'})
        self.assertIn('Done', result['answer'])
        events = self.server.agent.store.events(run['id'])
        failures = [item['data']['result'] for item in events
                    if item['type'] == 'tool.result' and item['data']['status'] == 'failed']
        self.assertTrue(any('check' in f and f['check']['exit_code'] == 1 for f in failures))
        self.assertTrue(any('check' in f and f['check']['exit_code'] == 0 and not f['check']['workspace_unchanged']
                            for f in failures))

    def test_http_requires_password_session_and_creates_normal_chat(self):
        self.fake_model(enumerate([('finish_answer', {
            'sections': [{'text': 'HTTP ready', 'kind': 'unverified', 'evidence': []}],
        })]))
        thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(self.server.shutdown)
        def call(path, body=None, cookie=''):
            connection = HTTPConnection('127.0.0.1', self.server.server_port)
            try:
                connection.request('GET' if body is None else 'POST', path,
                                   body=json.dumps(body) if body is not None else None,
                                   headers={'Origin': self.server.origin, 'X-GPT-Request': '1',
                                            'Content-Type': 'application/json', 'Cookie': cookie})
                response = connection.getresponse()
                return response.status, response.getheader('Set-Cookie'), json.loads(response.read())
            finally:
                connection.close()
        request = {'project': self.project['id'], 'prompt': 'Run over HTTP'}
        self.assertEqual(call('/api/runs/headless', request)[0], 401)
        status, cookie, _ = call('/api/auth/login', {'password': self.password})
        self.assertEqual(status, 200)
        cookie = cookie.split(';', 1)[0]
        status, _, body = call('/api/runs/headless', request, cookie)
        self.assertEqual(status, 202, body)
        run_id = body['run']['id']
        self.wait(run_id)
        status, _, body = call('/api/runs/' + run_id + '/result', cookie=cookie)
        self.assertEqual(status, 200)
        self.assertIn('HTTP ready', body['answer'])
        self.assertEqual(body['exit_status'], 0)

    def test_exact_command_gate_and_shell_created_file_receipts(self):
        check=[sys.executable,'-c',"from pathlib import Path;assert Path('shell.txt').is_file()"]
        self.router.projects.configure(self.project['id'],{'check_command':check})
        def command(argv):
            return ('run_command',{'argv':argv,'cwd':'.','timeout_seconds':5,'background':False})
        self.fake_model(enumerate([
            command([sys.executable,'-c',"from pathlib import Path;Path('shell.txt').write_text('saved')"]),
            command(check),
            ('finish_answer',{'sections':[{'text':'Verified','kind':'unverified','evidence':[]}]}),
        ]))
        run=self.server.agent.create_headless({'project':self.project['id'],'prompt':'Create a file and check it'})
        result=self.wait(run['id'])
        self.assertEqual(result['exit_status'],0,result['run'])
        self.assertIn({'path':'shell.txt','status':'created','source':'workspace'},result['changed_files'])
        (self.root/'after.txt').write_text('outside the run')
        self.assertEqual(self.server.agent.result(run['id'])['changed_files'],result['changed_files'])

    def test_checkpoint_preview_restores_exact_bytes_and_refuses_later_edits(self):
        original = self.root / 'original.txt'
        original.write_bytes(b'\xef\xbb\xbfbefore\r\n')
        baseline = self.router.files.read(self.project['id'], original.name)['content_hash']
        self.fake_model(enumerate([
            ('apply_patch', {'path': original.name, 'expected_hash': baseline,
                             'edits': [{'old_text': 'before', 'new_text': 'after'}]}),
            ('write_file', {'path': 'created.txt', 'expected_hash': None, 'content': 'new'}),
            ('finish_answer', {'sections': [{'text': 'Done', 'kind': 'unverified', 'evidence': []}]}),
        ]))
        run = self.server.agent.create_headless({'project': self.project['id'], 'prompt': 'Edit files'})
        result = self.wait(run['id'])
        self.assertEqual(result['exit_status'], 0, result)
        self.assertEqual(result['checkpoint']['file_count'], 2)
        checkpoints = self.router.checkpoints
        preview = checkpoints.preview(run['id'])
        self.assertTrue(preview['can_restore'])
        self.assertIn('+before', preview['files'][1]['diff'])
        with patch('agent.headless.authenticated_request', return_value=lambda path, body: (preview, {})) as connect:
            output = StringIO()
            with redirect_stdout(output):
                code = headless(['--server', self.server.origin, '--checkpoint', run['id'], '--json'], None)
            connect.assert_called_once_with(self.server.origin)
            self.assertEqual(code, 0)
            self.assertEqual(json.loads(output.getvalue()), preview)
        with self.assertRaises(APIError):
            checkpoints.restore(run['id'], 'unreviewed')
        self.assertEqual(checkpoints.restore(run['id'], preview['preview_token'])['restored'],
                         ['created.txt', 'original.txt'])
        self.assertEqual(original.read_bytes(), b'\xef\xbb\xbfbefore\r\n')
        self.assertFalse((self.root / 'created.txt').exists())

        self.fake_model(enumerate([
            ('write_file', {'path': 'created.txt', 'expected_hash': None, 'content': 'another run'}),
            ('finish_answer', {'sections': [{'text': 'Done', 'kind': 'unverified', 'evidence': []}]}),
        ]))
        other = self.server.agent.create_headless({'project': self.project['id'], 'prompt': 'Create file'})
        self.wait(other['id'])
        preview = checkpoints.preview(other['id'])
        (self.root / 'created.txt').write_text('later user edit')
        self.assertFalse(checkpoints.preview(other['id'])['can_restore'])
        with self.assertRaises(APIError) as conflict:
            checkpoints.restore(other['id'], preview['preview_token'])
        self.assertEqual(conflict.exception.status, 409)
        self.assertEqual((self.root / 'created.txt').read_text(), 'later user edit')

    def test_plan_is_read_only_and_skips_project_hooks_and_check(self):
        check = [sys.executable, '-c', 'raise SystemExit(1)']
        self.router.projects.configure(self.project['id'], {'check_command': check})
        self.router.policy.save([{'tool': '*', 'decision': 'allow'}])
        (self.root / 'source.txt').write_text('Project fact')
        self.fake_model(enumerate([
            ('read_file', {'path': 'source.txt', 'offset': 1, 'limit': 20}),
            ('finish_answer', {'sections': [
                {'text': 'Inspect project sources, then run tests.', 'kind': 'unverified', 'evidence': []},
            ]}),
        ]))
        run = self.server.agent.create_headless({'project': self.project['id'], 'prompt': 'Plan work', 'plan': True})
        result = self.wait(run['id'])
        self.assertEqual((result['run']['mode'], result['exit_status']), ('plan', 0), result)
        self.assertEqual(self.server.vault.get(run['chat_id'])['messages'][-1]['run_mode'], 'plan')
        stored = self.server.agent.store.get(run['id'])
        for tool in ('write_file', 'apply_patch', 'run_command', 'stop_command', 'git_push',
                     'github_merge_pr', 'memory_upsert', 'browser_evaluate'):
            with self.subTest(tool=tool), self.assertRaises(APIError) as denied:
                self.router.execute(tool, {}, stored, lambda: False)
            self.assertEqual(denied.exception.status, 403)
        names = {tool.get('name') for tool in self.router.schemas(stored)}
        self.assertIn('read_file', names)
        self.assertFalse({'write_file', 'run_command'} & names)
