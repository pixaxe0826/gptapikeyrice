"""Fail-closed Linux command sandbox for one project."""
from functools import lru_cache
from pathlib import Path
import os
import shutil
import subprocess
import sys
import time

from provider import APIError


NAMESPACE_FLAGS = (
    '--unshare-user', '--disable-userns', '--unshare-pid', '--unshare-ipc',
    '--new-session', '--die-with-parent', '--cap-drop', 'ALL',
)


@lru_cache(maxsize=8)
def _probe(path, interval):
    try:
        return subprocess.run([path, *NAMESPACE_FLAGS, '--unshare-net', '--ro-bind', '/', '/',
                               '--dev', '/dev', '--proc', '/proc', '--', '/bin/true'],
                              stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                              stderr=subprocess.DEVNULL, timeout=4).returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


def availability():
    if not sys.platform.startswith('linux'):
        return None, '이 샌드박스는 Linux에서 사용할 수 있습니다.'
    path = shutil.which('bwrap')
    if path is None:
        return None, 'bubblewrap이 설치되어 있지 않습니다.'
    if not _probe(path, int(time.monotonic() // 30)):
        return None, 'bubblewrap이 필요한 사용자·네트워크 네임스페이스를 열지 못했습니다.'
    return path, ''


def command_prefix(path, root, data, cwd, *, internet):
    # A user project may itself be under data/workspaces or /tmp. Re-bind
    # only that project after masking the entire private directory and temp dir.
    if root == data or data.is_relative_to(root) or root == Path('/tmp'):
        raise APIError('샌드박스 작업 폴더가 보호 경로와 겹칩니다.')
    args = [path, *NAMESPACE_FLAGS, '--ro-bind', '/', '/', '--dev', '/dev',
            '--proc', '/proc', '--tmpfs', '/tmp']
    if not data.is_relative_to(Path('/tmp')):
        args.extend(('--tmpfs', str(data)))
    # This directory commonly contains the user's session and agent sockets.
    runtime = Path('/run/user') / str(os.getuid())
    if runtime.is_dir() and not root.is_relative_to(runtime):
        args.extend(('--tmpfs', str(runtime)))
    args.extend(('--bind', str(root), str(root)))
    for archive in sorted(Path.home().glob('gpt-local-data-*.tar.gz')):
        if archive.is_file() and not archive.is_symlink():
            args.extend(('--ro-bind', '/dev/null', str(archive)))

    git = root / '.git'
    if git.is_symlink():
        raise APIError('샌드박스의 .git 경로는 심볼릭 링크일 수 없습니다.')
    if git.exists():
        args.extend(('--ro-bind', str(git), str(git)))
    if not internet:
        args.append('--unshare-net')
    args.extend(('--chdir', str(cwd), '--unsetenv', 'SSH_AUTH_SOCK', '--unsetenv',
                 'DBUS_SESSION_BUS_ADDRESS', '--unsetenv', 'XDG_RUNTIME_DIR',
                 '--setenv', 'TMPDIR', '/tmp', '--'))
    return args
