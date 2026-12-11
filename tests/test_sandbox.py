"""Bubblewrap uses the real command boundary and keeps app state private."""
import os
from pathlib import Path
import socket
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from app import ChatServer
from agent.sandbox import availability
from provider import APIError


class SandboxTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory(dir=os.environ.get('GPT_SANDBOX_TEST_ROOT')))).resolve()
        self.data = self.root / 'data'
        self.server = ChatServer(0, self.data)
        self.addCleanup(self.server.server_close)
        self.router = self.server.agent.router
        self.router.organizer.set_enabled(False)
        project = self.router.projects.create('Sandbox fixture')
        self.project = project['id']
        self.workspace = Path(project['root'])
        self.router.projects.configure(self.project, {'backend':'sandbox', 'internet':False})
        self.backend = self.router.backends.for_project(self.project)
        (self.workspace / '.git').mkdir()
        (self.workspace / '.git' / 'config').write_text('fixture')

    def test_mounts_fail_closed_without_bubblewrap_and_keep_git_read_only(self):
        with patch('agent.sandbox.availability', return_value=(None, 'unavailable')), self.assertRaises(APIError):
            self.backend.exec(self.project, 'test', ['true'])
        with patch('agent.sandbox.availability', return_value=('/usr/bin/bwrap', '')), patch.object(self.router.processes, 'start') as start:
            self.backend.exec(self.project, 'test', ['true'])
            prefix = start.call_args.kwargs['executable_prefix']
            self.assertIn('--unshare-net', prefix)
            self.assertLess(prefix.index('--tmpfs'), prefix.index('--bind'))
            self.assertEqual(prefix[-1], '--')
            git = str(self.workspace / '.git')
            self.assertIn(['--ro-bind', git, git], [prefix[i:i+3] for i in range(len(prefix))])

    def test_real_sandbox_hides_data_rejects_host_and_git_writes_and_blocks_network(self):
        if not availability()[0]:
            self.skipTest(availability()[1])
        (self.data / 'private-session-test.txt').write_text('test secret')
        listener = self.enterContext(socket.socket())
        listener.bind(('127.0.0.1', 0))
        listener.listen()
        probe = """
import pathlib, socket, sys
data, git, outside = map(pathlib.Path, sys.argv[1:4])
assert not data.exists()
pathlib.Path('in-project.txt').write_text('writable')
try:
    git.write_text('should not change')
except OSError:
    pass
else:
    raise AssertionError('Git metadata was writable')
try:
    outside.write_text('should not change')
except OSError:
    pass
try:
    socket.create_connection(('127.0.0.1', int(sys.argv[4])), timeout=.5)
except OSError:
    pass
else:
    raise AssertionError('Host loopback was reachable')
"""
        outside = self.root / 'outside.txt'
        self.router.projects.configure(self.project, {'backend':'sandbox','internet':False})
        result = self.backend.exec(self.project, 'real', [
            sys.executable, '-c', probe, str(self.data/'private-session-test.txt'),
            str(self.workspace/'.git/config'), str(outside), str(listener.getsockname()[1]),
        ])
        self.assertEqual(result['exit_code'], 0, result['stderr'])
        self.assertTrue((self.workspace/'in-project.txt').is_file())
        self.assertFalse(outside.exists())
        self.assertEqual((self.workspace/'.git/config').read_text(), 'fixture')
