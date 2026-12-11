"""Fail-closed Linux command sandbox for one project."""
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
import os
import re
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


TMP = Path('/tmp')
HOME = TMP / 'gpt-local-home'
SYSTEM_BIN = ('/usr/local/bin', '/usr/bin', '/bin')
SYSTEM_MOUNTS = frozenset(map(Path, ('/usr', '/etc', '/bin', '/sbin', '/lib', '/lib64',
                                    '/etc/hosts', '/etc/hostname', '/etc/resolv.conf', '/etc/localtime')))
HOME_ROOTS = tuple(map(Path, ('/home', '/root', '/var/home')))
REMOVABLE = Path('/run/media')
DATA_ROOTS = tuple(map(Path, ('/mnt', '/media', '/srv', '/opt', '/var/mnt'))) + (REMOVABLE,)
CREDENTIAL_NAMES = frozenset({
    '.ssh', '.gnupg', '.config', '.gitconfig', '.git-credentials', '.netrc',
    '.aws', '.azure', '.docker', '.kube', '.npmrc', '.pypirc', '.password-store',
    'keyrings',
})


@dataclass(frozen=True)
class Mount:
    mode: str
    target: Path
    source: Path | None = None

    def info(self):
        return {'mode': self.mode, 'target': str(self.target),
                **({'source': str(self.source)} if self.source is not None else {})}


def inside(path, roots):
    return any(path.is_relative_to(root) for root in roots)


def overlaps(path, roots):
    return inside(path, roots) or any(root.is_relative_to(path) for root in roots)


def credential_path(path):
    from .files import secret_name
    return any(part.lower() in CREDENTIAL_NAMES or secret_name(part) for part in path.parts)


def host_mounts():
    if not sys.platform.startswith('linux'):
        return set()
    try:
        lines = Path('/proc/self/mountinfo').read_bytes().splitlines()
        return {
            Path(os.fsdecode(re.sub(rb'\\([0-7]{3})', lambda m: bytes([int(m[1], 8)]), line.split()[4])))
            for line in lines
        } - {Path('/')}
    except (OSError, IndexError, ValueError) as exc:
        raise APIError('호스트 마운트 목록을 읽지 못했습니다.', 503) from exc


def read_paths(values, root, private, *, mounts=None):
    """Allow explicit exceptions only on data paths, outside all private areas."""
    if not isinstance(values, list) or len(values) > 16:
        raise APIError('추가 읽기 경로는 최대 16개까지 지정할 수 있습니다.')
    if not values:
        return []
    if mounts is None:
        mounts = host_mounts()
    protected = (*HOME_ROOTS, Path.home().resolve(), private, TMP, Path('/dev'), Path('/proc'),
                 Path('/sys'), root)

    def blocked(path):
        runtime = Path('/run')
        return overlaps(path, protected) or (overlaps(path, (runtime,)) and not path.is_relative_to(REMOVABLE))

    paths = []
    for value in values:
        if not isinstance(value, str) or not value or len(value) > 4096 or '\0' in value:
            raise APIError('추가 읽기 경로를 확인하세요.')
        path = Path(value)
        if not path.is_absolute() or '..' in path.parts or credential_path(path) or blocked(path):
            raise APIError('추가 읽기 경로는 보호 경로 밖의 절대 경로여야 합니다.')
        try:
            resolved = path.resolve(strict=True)
        except (OSError, RuntimeError) as exc:
            raise APIError('추가 읽기 경로를 열 수 없습니다.') from exc
        if (not resolved.is_dir() or credential_path(resolved) or blocked(resolved)
                or not inside(resolved, (*DATA_ROOTS, *(mounts - SYSTEM_MOUNTS)))
                or any(resolved in mount.parents for mount in mounts)):
            raise APIError('추가 읽기 경로에는 별도의 호스트 데이터 폴더를 지정하세요.')
        if resolved not in paths:
            if overlaps(resolved, paths):
                raise APIError('추가 읽기 경로는 서로 겹칠 수 없습니다.')
            paths.append(resolved)
    return paths


def node_toolchain(home, homes, private, mounts):
    # Resolve PATH aliases to the versioned distribution. A shared prefix
    # such as ~/.local can have the same bin/lib layout alongside user data.
    for entry in os.get_exec_path():
        directory = Path(entry)
        if (not directory.is_absolute() or '..' in directory.parts or credential_path(directory)
                or (directory not in map(Path, SYSTEM_BIN) and not directory.is_relative_to(home))):
            continue
        try:
            node = (directory / 'node').resolve(strict=True)
            if node.parent.name != 'bin' or not node.is_file() or not os.access(node, os.X_OK):
                continue
            if not inside(node, homes):
                return None  # A system Node already precedes a home installation.
            distribution = node.parent.parent
            if (home not in distribution.parents or overlaps(distribution, (private,))
                    or not re.fullmatch(r'(?:node-)?v\d+\.\d+\.\d+(?:-[\w-]+)?', distribution.name)
                    or credential_path(node) or any(distribution in mount.parents for mount in mounts)):
                continue
            npm = (directory / 'npm').resolve(strict=True)
            if (npm == distribution / 'lib/node_modules/npm/bin/npm-cli.js' and npm.is_file()
                    and (npm.parent.parent / 'package.json').is_file()):
                return distribution
        except (OSError, RuntimeError):
            continue
    return None


def layout(root, data, extra_read_paths=None):
    mounted = host_mounts()
    home = Path.home().resolve()
    homes = (*HOME_ROOTS, home)
    private = (*homes, data, HOME, Path('/run'), Path('/dev'), Path('/proc'), Path('/sys'))
    if (inside(root, (HOME, Path('/run'), Path('/dev'), Path('/proc'), Path('/sys')))
            or any(path.is_relative_to(root) for path in (*private, TMP, *DATA_ROOTS))
            or credential_path(root) or any(root in mount.parents for mount in mounted)):
        raise APIError('샌드박스 작업 폴더가 보호 경로 또는 하위 마운트와 겹칩니다.')

    mounts = [Mount('ro', Path('/'), Path('/')), Mount('dev', Path('/dev')),
              Mount('proc', Path('/proc')), Mount('tmpfs', TMP)]
    masks = set((*homes, data, *DATA_ROOTS, Path('/run'), Path('/sys'))) | (mounted - SYSTEM_MOUNTS)
    covered = [TMP, Path('/dev'), Path('/proc')]
    for target in sorted(masks, key=lambda path: (len(path.parts), path)):
        if inside(target, covered):
            continue
        if target.is_dir():
            covered.append(target)
            mounts.append(Mount('masked', target))
        elif target in mounted:
            mounts.append(Mount('masked-file', target, Path('/dev/null')))

    # systemd-resolved can keep the resolver configuration below /run.
    resolver = Path('/etc/resolv.conf').resolve()
    if resolver.is_relative_to(Path('/run')) and resolver.is_file():
        mounts.append(Mount('ro', resolver, resolver))

    toolchain = node_toolchain(home, homes, data, mounted)
    search = list(SYSTEM_BIN)
    if toolchain is not None:
        if overlaps(toolchain, (root,)):
            raise APIError('샌드박스 작업 폴더가 Node.js 도구 경로와 겹칩니다.')
        mounts.append(Mount('ro', toolchain, toolchain))
        search.insert(0, str(toolchain / 'bin'))
    for target in read_paths([] if extra_read_paths is None else extra_read_paths, root, data, mounts=mounted):
        mounts.append(Mount('ro', target, target))

    mounts.append(Mount('rw', root, root))
    git = root / '.git'
    if git.is_symlink():
        raise APIError('샌드박스의 .git 경로는 심볼릭 링크일 수 없습니다.')
    if git.exists():
        mounts.append(Mount('ro', git, git))
    return mounts, os.pathsep.join(search)


def command_prefix(path, cwd, *, internet, mount_layout):
    mounts, search = mount_layout
    args = [path, *NAMESPACE_FLAGS, '--clearenv']
    for mount in mounts:
        flag = {'ro': '--ro-bind', 'masked-file': '--ro-bind', 'rw': '--bind', 'dev': '--dev', 'proc': '--proc',
                'tmpfs': '--tmpfs', 'masked': '--tmpfs'}[mount.mode]
        args.append(flag)
        if mount.source is not None:
            args.append(str(mount.source))
        args.append(str(mount.target))
    for mount in mounts:
        if mount.mode == 'masked':
            args.extend(('--remount-ro', str(mount.target)))
    if not internet:
        args.append('--unshare-net')
    args.extend(('--perms', '0700', '--dir', str(HOME), '--chdir', str(cwd),
                 '--setenv', 'HOME', str(HOME), '--setenv', 'PATH', search,
                 '--setenv', 'TMPDIR', str(TMP), '--setenv', 'LANG', 'C.UTF-8',
                 '--setenv', 'GIT_TERMINAL_PROMPT', '0', '--'))
    return args
