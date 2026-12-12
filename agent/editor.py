"""Non-persistent diagnostics and formatting of one workspace editor buffer."""
from difflib import unified_diff
import json
from pathlib import Path
import re
from subprocess import TimeoutExpired
from threading import BoundedSemaphore
from time import monotonic

from provider import APIError
from runtime_paths import bundled_ruff, coding_python
from .files import redact

LIMIT = 128_000
TIMEOUT = 5
PYTHON = {'.py', '.pyw', '.pyi'}
JAVASCRIPT = {'.js', '.mjs', '.cjs', '.jsx'}
SHELL = {'.sh', '.bash', '.ksh', '.dash'}
PRETTIER = {
    **dict.fromkeys(JAVASCRIPT, 'babel'),
    **dict.fromkeys(('.ts', '.tsx', '.mts', '.cts'), 'typescript'),
    '.json': 'json', '.html': 'html', '.htm': 'html',
    '.css': 'css', '.scss': 'scss', '.less': 'less',
    '.md': 'markdown', '.markdown': 'markdown',
    '.yaml': 'yaml', '.yml': 'yaml',
}

# The input is parsed from stdin. The helper does not import or execute files
# from the project, and excludes executables found on project-local PATH entries.
INSPECT = r"""
import json, os, shutil, sys
from pathlib import Path

source = sys.stdin.buffer.read().decode('utf-8')
kind = sys.argv[1]
result = {'tools': {}, 'diagnostics': []}
root = Path(sys.argv[2]).resolve()
path = os.pathsep.join(part for part in os.get_exec_path()
                      if Path(part).is_absolute() and not Path(part).resolve().is_relative_to(root))
os.environ['NoDefaultCurrentDirectoryInExePath'] = '1'
for name in ('ruff', 'node', 'shellcheck', 'prettier'):
    exe = shutil.which(name, path=path)
    if exe and not Path(exe).resolve().is_relative_to(root):
        result['tools'][name] = exe

def reject_constant(value):
    raise ValueError('Invalid JSON constant: ' + value)

try:
    if kind == 'python':
        compile(source, '<editor>', 'exec', dont_inherit=True)
    elif kind == 'json':
        json.loads(source, parse_constant=reject_constant)
except (SyntaxError, ValueError, RecursionError) as error:
    result['diagnostics'].append({
        'line': getattr(error, 'lineno', None) or 1,
        'column': getattr(error, 'offset', None) or getattr(error, 'colno', None) or 1,
        'severity': 'error',
        'message': getattr(error, 'msg', str(error)),
    })
print(json.dumps(result))
"""


def diff(before, after, path, *, original='원본'):
    lines = unified_diff(before.splitlines(keepends=True), after.splitlines(keepends=True),
                         fromfile=f'{original}/{path}', tofile=f'편집기/{path}', n=3)
    return ''.join(line if line.endswith('\n') else line + '\n\\ No newline at end of file\n'
                   for line in lines)[:200_000]


def formatted_result(code, out, text, path, formatter):
    if code or (text.strip() and not out.strip()):
        raise APIError('정리 도구가 파일을 처리하지 못했습니다. 문법을 확인하세요.', 422)
    if len(out) > LIMIT:
        raise APIError('정리 결과가 편집기 분석 한도를 초과했습니다.', 413)
    formatted = out.decode('utf-8').replace('\r\n','\n')
    return {'formatter':formatter, 'content':formatted, 'diff':diff(text, formatted, path)}


def diagnostic(line, column, severity, message, checker):
    return {'line':max(1, int(line or 1)), 'column':max(1, int(column or 1)),
            'severity':severity, 'message':redact(message)[:600], 'checker':checker}


def optional_diagnostics(checker, code, out, err):
    if checker == 'ruff' and code in (0, 1):
        return [diagnostic(item['location']['row'], item['location']['column'], 'warning',
                           ' '.join(filter(None, (item.get('code'), item['message']))), checker)
                for item in json.loads(out or b'[]')[:100]]
    if checker == 'shellcheck' and code in (0, 1):
        return [diagnostic(item['line'], item['column'],
                           'error' if item['level']=='error' else 'warning',
                           f"SC{item['code']} {item['message']}", checker)
                for item in json.loads(out or b'{}').get('comments', [])[:100]]
    if checker == 'node --check':
        if code == 0:
            return []
        info = err.decode('utf-8', errors='replace')
        location = re.search(r'^\[stdin\]:(\d+)', info, re.M)
        caret = re.search(r'^([ \t]*)\^', info, re.M)
        message = re.search(r'^SyntaxError:\s*([^\n]+)', info, re.M)
        if message:
            return [diagnostic(location[1] if location else 1, len(caret[1])+1 if caret else 1,
                               'error', message[1], checker)]
    raise APIError('검사 도구가 결과를 반환하지 못했습니다: '+checker, 503)


class EditorTools:
    def __init__(self, files, backends):
        self.files = files
        self.backends = backends
        self.slots = BoundedSemaphore(3)

    def snapshot(self, body):
        project_id, path, text = (body.get(key) for key in ('project_id', 'path', 'content'))
        target = self.files.path(project_id, path)
        if not isinstance(text, str) or '\0' in text:
            raise APIError('편집기 내용을 확인하세요.')
        try:
            data = text.encode('utf-8')
        except UnicodeEncodeError as exc:
            raise APIError('UTF-8 텍스트만 검사할 수 있습니다.') from exc
        if len(data) > LIMIT:
            raise APIError('편집기 분석 한도는 128 KB입니다.', 413)
        return project_id, path, target.suffix.lower(), text, data

    def execute(self, action, body):
        project_id, path, suffix, text, data = self.snapshot(body)
        if action == 'compare':
            try:
                disk = self.files.read(project_id, path, limit=2000)
            except APIError as exc:
                if exc.status != 404:
                    raise
                disk = None
            return {'diff':diff(disk['content'] if disk else '', text, path, original='디스크'), 'disk':disk}

        if not self.slots.acquire(blocking=False):
            raise APIError('다른 파일을 검사 중입니다. 잠시 후 다시 시도하세요.', 429)
        try:
            return self.analyze(action, project_id, path, suffix, text, data)
        except TimeoutExpired:
            raise APIError('편집기 검사 시간이 초과됐습니다.', 504) from None
        except (OSError, ValueError, KeyError) as exc:
            raise APIError('편집기 도구를 시작하거나 결과를 읽지 못했습니다.', 503) from exc
        finally:
            self.slots.release()

    def analyze(self, action, project_id, path, suffix, text, data):
        backend = self.backends.for_project(project_id)
        deadline = monotonic() + TIMEOUT

        def run(argv, *, executor=backend):
            remaining = deadline - monotonic()
            if remaining <= 0:
                raise TimeoutExpired(argv, TIMEOUT)
            return executor.capture(project_id, argv, data, timeout=remaining)

        kind = 'python' if suffix in PYTHON else 'json' if suffix=='.json' else ''
        native_ruff = bundled_ruff() if kind=='python' else None
        if action=='format' and native_ruff:
            argv = [native_ruff, 'format', '--isolated', '--no-cache', '--stdin-filename', 'editor'+suffix, '-']
            code, out, _ = run(argv, executor=self.backends.local)
            return formatted_result(code, out, text, path, 'ruff format')

        python = (coding_python() or 'python3') if backend.name=='local' else 'python3'
        root = '/workspace' if backend.name=='container' else self.files.projects.get(project_id)['root']
        code, out, _ = run([python, '-I', '-c', INSPECT, kind if action=='check' else '', root])
        if code != 0:
            raise APIError('선택한 실행 환경에서 Python 검사 도구를 시작할 수 없습니다.', 503)
        result = json.loads(out)
        tools = result['tools']
        formatter = 'ruff format' if kind=='python' and (native_ruff or 'ruff' in tools) else (
            'prettier' if suffix in PRETTIER and 'prettier' in tools else None)
        if action == 'format':
            if not formatter:
                raise APIError('이 파일의 정리 도구가 실행 환경에 없습니다.', 409)
            if formatter == 'ruff format':
                argv = [tools['ruff'], 'format', '--isolated', '--stdin-filename', 'editor'+suffix, '-']
            else:
                argv = [tools['prettier'], '--no-config', '--no-editorconfig', '--parser', PRETTIER[suffix]]
            code, out, _ = run(argv)
            return formatted_result(code, out, text, path, formatter)

        checker = {'python':'Python compile', 'json':'JSON parse'}.get(kind)
        checkers = [checker] if checker else []
        problems = [diagnostic(**item, checker=checker) for item in result['diagnostics']]
        extra = None
        ruff = native_ruff or tools.get('ruff')
        if kind=='python' and ruff and not problems:
            flags = ['--no-cache'] if native_ruff else []
            extra = ('ruff', [ruff, 'check', '--isolated', *flags, '--output-format', 'json',
                             '--stdin-filename', 'editor'+suffix, '-'])
        if suffix in JAVASCRIPT- {'.jsx'} and 'node' in tools:
            mode = 'commonjs' if suffix=='.cjs' else 'module'
            extra = ('node --check', [tools['node'], '--input-type='+mode, '--check', '-'])
        if suffix in SHELL and 'shellcheck' in tools:
            extra = ('shellcheck', [tools['shellcheck'], '--norc', '--format=json1', '-'])
        if extra:
            name, argv = extra
            checkers.append(name)
            executor = self.backends.local if name=='ruff' and native_ruff else backend
            code, out, err = run(argv, executor=executor)
            problems.extend(optional_diagnostics(name,code,out,err))
        return {'backend':backend.name, 'checkers':checkers, 'diagnostics':problems, 'formatter':formatter}
