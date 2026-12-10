from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import threading
from types import SimpleNamespace
import unittest

from agent.mcp import function_name
from agent.replay import model_result
from agent.store import RunStore
from agent.tools import ToolRouter
from knowledge import KnowledgeVault
from provider import APIError


ECHO = """
def reply(message):
    method, params = message['method'], message.get('params', {})
    if method == 'server/discover':
        if LEGACY:
            return {'error': {'code': -32601, 'message': 'Unavailable'}}
        return {'result': {'supportedVersions': ['2026-07-28'], 'serverInfo': {'name': 'Echo', 'version': '1.0'},
                           'capabilities': {'tools': {}}}}
    if method == 'initialize':
        return {'result': {'protocolVersion': '2025-11-25', 'capabilities': {'tools': {}},
                           'serverInfo': {'name': 'Echo', 'version': '1.0'}}}
    if method == 'tools/list':
        return {'result': {**({} if LEGACY else {'cacheScope':'private','ttlMs':0,'resultType':'complete'}), 'tools': [
            {'name': 'echo', 'description': 'Echo text', 'inputSchema': {'type':'object',
             'properties': {'text': {'anyOf': [{'type':'string'}, {'type':'number'}]}}},
             'annotations': {'readOnlyHint': True}},
            {'name': 'crash', 'inputSchema': {'type': 'object'}},
        ]}}
    if method == 'tools/call':
        if params['name'] == 'crash':
            raise SystemExit(4)
        return {'result': {'resultType':'complete', 'content': [
            {'type':'text', 'text': str(params['arguments']['text'])}
        ], 'isError': False}}
"""


class MCPTests(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.base = Path(temporary.name)
        data = self.base / 'data'
        self.store = RunStore(data)
        self.secrets = {}
        def secret_backend(name):
            return SimpleNamespace(load=lambda: self.secrets[name],
                                   save=lambda value: self.secrets.__setitem__(name, value),
                                   delete=lambda: self.secrets.pop(name, None))
        server = SimpleNamespace(vault=KnowledgeVault(data), secret_backend=secret_backend)
        self.router = ToolRouter(SimpleNamespace(store=self.store, server=server), data, self.base / 'app')
        self.addCleanup(self.router.close)
        self.project = self.router.projects.create()
        self.pid = self.project['id']
        self.run, _ = self.store.create('chat', 'answer', 'request', {'model': 'a', 'reasoning_effort': 'default',
                                       'unattended': True}, [], self.pid)

    def setup_stdio(self, legacy=False):
        server = Path(self.project['root']) / 'echo.py'
        server.write_text('import json, os, sys\nLEGACY = ' + str(legacy) + '\n' + ECHO + """
print(os.environ['ECHO_TEST_SECRET'], file=sys.stderr, flush=True)
for line in sys.stdin:
    message = json.loads(line)
    if 'id' in message:
        print(json.dumps(dict(reply(message), jsonrpc='2.0', id=message['id'])), flush=True)
""", encoding='utf-8')
        self.router.mcp.import_config('', '''
[mcp_servers.echo]
command = ''' + json.dumps(sys.executable) + '''
args = ["echo.py"]
permission = "auto"
tool_timeout_sec = 4
[mcp_servers.echo.env]
ECHO_TEST_SECRET = "disposable-echo-secret-314"
''')

    def test_stdio_current_and_full_redacted_journal_payload(self):
        self.setup_stdio()
        names = [definition['name'] for definition in self.router.schemas(self.run)]
        self.assertFalse(any(name.startswith('mcp__') for name in names))
        self.assertEqual(self.router.mcp.connections, {})
        self.router.execute('load_tools', {'groups': ['mcp']}, self.run, lambda: False)
        schema = {definition['name']: definition for definition in self.router.schemas(self.run)}['mcp__echo__echo']
        self.assertFalse(schema['strict'])
        self.assertIn('anyOf', schema['parameters']['properties']['text'])
        result = self.router.execute('mcp__echo__echo', {'text': 1.5}, self.run, lambda: False)
        self.assertEqual(result['mcp_result']['content'][0]['text'], '1.5')
        value = 'disposable-echo-secret-314' + 'a' * 85000
        result = self.router.execute('mcp__echo__echo', {'text': value}, self.run, lambda: False)
        self.assertNotIn('disposable-echo-secret-314', json.dumps(result))
        observed = self.router.record_evidence('mcp__echo__echo', {}, result, self.run, 'tool', 'succeeded')
        self.assertTrue(model_result('mcp__echo__echo', {}, observed, 'tool', 10000)['truncated'])
        source = self.router.evidence.get(observed['evidence'][0]['id'])
        self.assertEqual(source['kind'], 'operation')
        self.assertGreater(len(source['snapshot']), 85000)
        status = self.router.mcp.listing(self.pid, self.pid)[0]
        self.assertEqual(status['protocol'], '2026-07-28')
        self.assertIn('[REDACTED]', status['logs'])
        self.assertNotIn(value[:26], json.dumps(status))

    def test_legacy_crash_and_project_override(self):
        self.setup_stdio(legacy=True)
        self.router.execute('load_tools', {'groups': ['mcp']}, self.run, lambda: False)
        self.router.schemas(self.run)
        self.assertEqual(self.router.mcp.listing(self.pid, self.pid)[0]['protocol'], '2025-11-25')
        with self.assertRaises(APIError):
            self.router.execute('mcp__echo__crash', {}, self.run, lambda: False)
        self.assertEqual(self.router.mcp.listing(self.pid, self.pid)[0]['status'], 'error')
        self.router.mcp.refresh(self.pid, 'echo')
        self.router.schemas(self.run)
        self.assertEqual(self.router.execute('mcp__echo__echo', {'text': 'restarted'}, self.run, lambda: False)
                         ['mcp_result']['content'][0]['text'], 'restarted')
        self.router.mcp.set_enabled(self.pid, 'echo', False)
        self.assertNotIn('mcp__echo__echo', [item['name'] for item in self.router.schemas(self.run)])
        with self.assertRaises(APIError):
            self.router.execute('mcp__echo__echo', {'text': 'blocked'}, self.run, lambda: False)
        self.router.mcp.remove(self.pid, 'echo')
        self.assertTrue(self.secrets)
        self.assertEqual(len(function_name('echo', 'x.y' * 80)), 64)

    def test_plan_exposes_only_annotated_reads_without_launching_stdio(self):
        self.setup_stdio()
        config, _ = self.router.mcp.configuration('')['echo']
        self.router.mcp.put('', 'echo', dict(config, trusted=True))
        self.router.execute('load_tools', {'groups': ['mcp']}, self.run, lambda: False)
        self.run['config']['mode'] = 'plan'
        self.assertFalse(any(tool['name'].startswith('mcp__') for tool in self.router.schemas(self.run)))
        self.assertFalse(self.router.mcp.connections)
        self.router.mcp.refresh(self.pid, 'echo')
        names = {tool['name'] for tool in self.router.schemas(self.run)}
        self.assertIn('mcp__echo__echo', names)
        self.assertNotIn('mcp__echo__crash', names)
        self.assertEqual(self.router.execute('mcp__echo__echo', {'text': 'hello'}, self.run, lambda: False)
                         ['mcp_result']['content'][0]['text'], 'hello')

    def test_plan_denies_legacy_untrusted_and_revoked_servers(self):
        self.setup_stdio()
        mcp = self.router.mcp
        config, _ = mcp.configuration('')['echo']
        config.pop('trusted')
        with self.store.connect() as db:
            db.execute('UPDATE mcp_servers SET config=? WHERE name=?', (json.dumps(config), 'echo'))
        self.assertIs(mcp.configuration('')['echo'][0]['trusted'], False)
        self.router.execute('load_tools', {'groups': ['mcp']}, self.run, lambda: False)
        mcp.refresh(self.pid, 'echo')
        self.router.schemas(self.run)
        alias = 'mcp__echo__echo'
        self.assertEqual(mcp.call(alias, {'text': 'Act is allowed'}, self.run, lambda: False)['status'], 'completed')
        self.run['config']['mode'] = 'plan'
        self.assertNotIn('mcp', self.router.tool_catalog(self.run))
        with self.assertRaisesRegex(APIError, '신뢰한 MCP 서버'):
            mcp.call(alias, {'text': 'blocked'}, self.run, lambda: False)
        self.assertFalse(any(tool['name'].startswith('mcp__') for tool in self.router.schemas(self.run)))
        with self.assertRaises(APIError):
            mcp.put('', 'echo', dict(config, trusted='true'))
        mcp.put('', 'echo', dict(config, trusted=True))
        mcp.refresh(self.pid, 'echo')
        self.assertIn(alias, {tool['name'] for tool in self.router.schemas(self.run)})
        mcp.put('', 'echo', dict(config, trusted=False))
        with self.assertRaisesRegex(APIError, '신뢰한 MCP 서버'):
            mcp.call(alias, {'text': 'blocked after revocation'}, self.run, lambda: False)

    def test_import_cannot_set_its_own_trust(self):
        self.router.mcp.import_config('', '[mcp_servers.echo]\ncommand = "echo"\ntrusted = true')
        self.assertIs(self.router.mcp.configuration('')['echo'][0]['trusted'], False)

    def test_global_connection_uses_its_own_working_directory(self):
        self.setup_stdio()
        config, credentials = self.router.mcp.configuration('')['echo']
        del config['env_names']
        config['args'] = [str(Path(self.project['root']) / 'echo.py')]
        config['env'] = json.loads(self.secrets[credentials])['env']
        self.router.mcp.put('', 'echo', config)
        self.router.mcp.refresh(None, 'echo')
        listing = self.router.mcp.listing(None, '')[0]
        self.assertEqual(listing['protocol'], '2026-07-28')
        self.assertIn('echo', [tool['name'] for tool in listing['tools']])
        self.assertEqual(self.router.mcp.connections[(None, 'echo')].cwd, (self.store.directory / 'mcp-global').resolve())

    def test_streamable_http_uses_version_and_auth(self):
        namespace = {'LEGACY': False}
        exec(ECHO, namespace)
        captured = []
        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_POST(self):
                message = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
                captured.append((self.headers['Authorization'], self.headers['MCP-Protocol-Version'], message['method']))
                if 'id' not in message:
                    self.send_response(202)
                    self.end_headers()
                    return
                body = json.dumps(dict(namespace['reply'](message), jsonrpc='2.0', id=message['id'])).encode()
                self.send_response(200)
                self.send_header('Content-Type', 'application/json')
                self.send_header('Content-Length', str(len(body)))
                self.end_headers()
                self.wfile.write(body)
        endpoint = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        self.addCleanup(endpoint.server_close)
        threading.Thread(target=endpoint.serve_forever, daemon=True).start()
        self.addCleanup(endpoint.shutdown)
        self.router.mcp.put(self.pid, 'http', {'url': f'http://127.0.0.1:{endpoint.server_port}/mcp',
                                               'permission':'auto', 'bearer_token':'disposable-mcp-test-auth'})
        self.router.execute('load_tools', {'groups': ['mcp']}, self.run, lambda: False)
        self.router.schemas(self.run)
        response = self.router.execute('mcp__http__echo', {'text': 'hello'}, self.run, lambda: False)
        self.assertEqual(response['mcp_result']['content'][0]['text'], 'hello')
        self.assertIn(('Bearer disposable-mcp-test-auth', '2026-07-28', 'tools/call'), captured)
