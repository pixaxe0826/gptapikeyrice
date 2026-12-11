"""Bubblewrap uses the real command boundary and keeps app state private."""
import os
from pathlib import Path
import socket
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from app import ChatServer
from agent.sandbox import HOME, availability, host_mounts, layout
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
            self.assertIn('--clearenv', prefix)
            self.assertLess(prefix.index('--tmpfs'), prefix.index('--bind'))
            self.assertEqual(prefix[-1], '--')
            git = str(self.workspace / '.git')
            self.assertIn(['--ro-bind', git, git], [prefix[i:i+3] for i in range(len(prefix))])
            status = self.router.backends.status(self.project)
            self.assertIn({'mode':'ro', 'target':git, 'source':git}, status['sandbox_mounts'])
            self.assertEqual(status['sandbox_home'], str(HOME))

    def test_only_node_distribution_from_path_is_restored(self):
        home = self.root / 'home' / 'user'
        distribution = home / 'tools' / 'node-v22.23.5-linux-x64'
        blocked = home / '.ssh' / 'v22.23.5'
        generic = home / '.local'
        for tree in (distribution, blocked, generic):
            bin_dir = tree / 'bin'
            bin_dir.mkdir(parents=True)
            node = bin_dir / 'node'
            node.touch(mode=0o755)
            package = tree / 'lib/node_modules/npm'
            (package / 'bin').mkdir(parents=True)
            (package / 'package.json').touch()
            npm = package / 'bin/npm-cli.js'
            npm.touch()
            (bin_dir / 'npm').symlink_to(npm)
        # Even a convincing layout behind a credential directory or its alias is excluded.
        alias = home / 'credential-alias'
        alias.symlink_to(blocked, target_is_directory=True)
        node_alias = home / 'node'
        node_alias.symlink_to(distribution, target_is_directory=True)
        with patch('agent.sandbox.Path.home', return_value=home), patch('agent.sandbox.os.get_exec_path',
                return_value=[str(p / 'bin') for p in (blocked, alias, generic, node_alias)]):
            mounts, search = layout(self.workspace, self.data)
        self.assertIn(distribution, [m.source for m in mounts if m.mode == 'ro'])
        self.assertTrue(any(home.is_relative_to(m.target) for m in mounts if m.mode in ('masked', 'tmpfs')))
        self.assertTrue(search.startswith(str(distribution / 'bin') + os.pathsep))
        self.assertFalse(any(m.source in (home, blocked, alias, generic) for m in mounts))

    def test_read_paths_are_project_scoped_and_block_private_paths_and_overlaps(self):
        data_mount = self.root / 'host-data'
        approved = data_mount / 'shared'
        approved.mkdir(parents=True)
        private_alias = data_mount / 'private-alias'
        private_alias.symlink_to(self.data, target_is_directory=True)
        secret = data_mount / '.aws'
        secret.mkdir()
        with (patch('agent.sandbox.host_mounts', return_value={data_mount}),
              patch('agent.sandbox.HOME_ROOTS', (self.root / 'host-home',)),
              patch('agent.sandbox.Path.home', return_value=self.root / 'host-home'),
              patch('agent.sandbox.TMP', self.root / 'sandbox-tmp')):
            self.assertEqual(self.router.projects.get(self.project)['config']['sandbox_read_paths'], [])
            for value in ('relative', str(self.data), str(private_alias), str(secret), str(self.workspace)):
                with self.subTest(value=value), self.assertRaises(APIError):
                    self.router.projects.configure(self.project, {'sandbox_read_paths':[value]})
            project = self.router.projects.configure(self.project, {'sandbox_read_paths':[str(approved)]})
            other = self.router.projects.create('Separate project')
            self.assertEqual(other['config']['sandbox_read_paths'], [])
            mounts, _ = layout(self.workspace, self.data, project['config']['sandbox_read_paths'])
            self.assertLess(next(i for i,m in enumerate(mounts) if m.target == data_mount),
                            next(i for i,m in enumerate(mounts) if m.source == approved and m.mode == 'ro'))
            self.router.projects.configure(self.project, {'sandbox_read_paths':[]})
            self.assertEqual(self.router.projects.get(self.project)['config']['sandbox_read_paths'], [])

    def test_host_mountinfo_decodes_mount_names_and_skips_root(self):
        value = b'1 0 0:1 / / ro - ext4 /dev/root ro\n2 1 0:2 / /srv/a\\040b ro - cifs server ro\n'
        with patch('agent.sandbox.sys.platform', 'linux'), patch('agent.sandbox.Path.read_bytes', return_value=value):
            self.assertEqual(host_mounts(), {Path('/srv/a b')})

    def test_real_sandbox_hides_data_rejects_host_and_git_writes_and_blocks_network(self):
        if not availability()[0]:
            self.skipTest(availability()[1])
        (self.data / 'private-session-test.txt').write_text('test secret')
        home_folder = self.root / 'another-home'
        home_folder.mkdir()
        (home_folder / 'fixture.txt').touch()
        host_home = Path.home()
        hidden_paths = [host_home / '.ssh', self.data / 'private-session-test.txt', home_folder / 'fixture.txt',
                        *host_home.parent.glob('*/.ssh')]
        listener = self.enterContext(socket.socket())
        listener.bind(('127.0.0.1', 0))
        listener.listen()
        probe = """
import os, pathlib, shutil, socket, subprocess, sys
git, outside = map(pathlib.Path, sys.argv[1:3])
for hidden in map(pathlib.Path, sys.argv[4:]):
    assert not hidden.exists(), hidden
assert 'GPT_SANDBOX_PRIVATE_FIXTURE' not in os.environ
assert pathlib.Path.home().stat().st_mode & 0o777 == 0o700
(pathlib.Path.home() / 'cache.txt').write_text('discarded')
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
else:
    raise AssertionError('Host directory was writable')
try:
    socket.create_connection(('127.0.0.1', int(sys.argv[3])), timeout=.5)
except OSError:
    pass
else:
    raise AssertionError('Host loopback was reachable')
for command in ('git', 'node', 'npm'):
    if shutil.which(command):
        subprocess.run([command, '--version'], check=True)
"""
        outside = self.root / 'outside.txt'
        self.router.projects.configure(self.project, {'backend':'sandbox','internet':False})
        # An isolated fixture below /tmp still needs an outside path on the read-only root.
        if self.root.is_relative_to(Path('/tmp')):
            outside = Path('/etc/gpt-local-sandbox-write-test')
        with patch.dict(os.environ, {'GPT_SANDBOX_PRIVATE_FIXTURE':'private test value'}):
            result = self.backend.exec(self.project, 'real', [
                'python3', '-c', probe, str(self.workspace/'.git/config'), str(outside),
                str(listener.getsockname()[1]), *map(str, hidden_paths),
            ])
        self.assertEqual(result['exit_code'], 0, result['stderr'])
        self.assertTrue((self.workspace/'in-project.txt').is_file())
        self.assertFalse(outside.exists())
        self.assertEqual((self.workspace/'.git/config').read_text(), 'fixture')
        clean = self.backend.exec(self.project, 'real', ['test', '!', '-e', str(HOME / 'cache.txt')])
        self.assertEqual(clean['exit_code'], 0, clean['stderr'])

    def test_real_sandbox_mounts_an_explicit_exception_read_only(self):
        if not availability()[0]:
            self.skipTest(availability()[1])
        shared = Path(self.enterContext(TemporaryDirectory(prefix='gpt-local-sandbox-', dir='/var/tmp')))
        target = shared / 'fixture.txt'
        target.write_text('read only')
        with patch('agent.sandbox.host_mounts', return_value=host_mounts() | {shared}):
            before = self.backend.exec(self.project, 'real', ['test', '!', '-e', str(target)])
            self.assertEqual(before['exit_code'], 0, before['stderr'])
            self.router.projects.configure(self.project, {'sandbox_read_paths':[str(shared)]})
            shell = 'test "$(cat "$1")" = "read only" && ! (printf changed > "$1")'
            result = self.backend.exec(self.project, 'real', ['sh', '-c', shell, 'sh', str(target)])
            self.assertEqual(result['exit_code'], 0, result['stderr'])
            self.assertEqual(target.read_text(), 'read only')
