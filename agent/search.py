"""Bounded search of files eligible for the workspace's file tools."""
from fnmatch import fnmatchcase
from functools import lru_cache
import os
from pathlib import Path
import re
import shutil
import subprocess

from provider import APIError
from .files import MAX_FILE, SKIP, redact, secret_name
from .store import encode


def matches(path, pattern):
    parts = path.split('/')
    patterns = pattern.split('/')

    @lru_cache(None)
    def visit(index, component):
        if component == len(patterns):
            return index == len(parts)
        if patterns[component] == '**':
            return visit(index, component + 1) or (index < len(parts) and visit(index + 1, component))
        return (index < len(parts) and fnmatchcase(parts[index], patterns[component])
                and visit(index + 1, component + 1))

    return fnmatchcase(parts[-1], pattern) if '/' not in pattern else visit(0, 0)


def paths(files, project_id, path, pattern):
    base = files.path(project_id, path, directory=True)
    root = Path(files.projects.get(project_id)['root']).resolve()
    if not base.is_dir():
        raise APIError('검색할 폴더가 없습니다.', 404)
    if not pattern or len(pattern) > 512 or pattern.count('/') > 64:
        raise APIError('glob 패턴을 확인하세요.')
    for folder, directories, names in os.walk(base, followlinks=False):
        directory = Path(folder)
        directories[:] = sorted(
            name for name in directories
            if name.lower() not in SKIP and not secret_name(name)
            and not (directory / name).is_symlink()
            and (directory / name).resolve().is_relative_to(root)
        )
        if len(directory.relative_to(base).parts) >= 64:
            directories.clear()
        for name in sorted(names):
            entry = directory / name
            if name.lower() in SKIP or secret_name(name) or entry.is_symlink():
                continue
            if not matches(entry.relative_to(base).as_posix(), pattern):
                continue
            try:
                target = files.path(project_id, entry.relative_to(root).as_posix())
                if target.is_file():
                    yield target.relative_to(root).as_posix()
            except (APIError, OSError, RuntimeError):
                continue


def append_result(results, value, limit, budget):
    size = len(encode(value)) + 1
    if len(results) >= limit or size > budget:
        return -1
    results.append(value)
    return budget - size


def glob_files(files, project_id, *, path, glob, limit, cancelled):
    if not 1 <= limit <= 1000:
        raise APIError('파일 목록 범위를 확인하세요.')
    results, budget = [], 7400
    for name in paths(files, project_id, path, glob):
        if cancelled():
            break
        budget = append_result(results, name, limit, budget)
        if budget < 0:
            return {'paths': results, 'truncated': True}
    return {'paths': results, 'truncated': False}


def find_lines(rg, regex, data, lines, limit):
    if rg:
        try:
            result = subprocess.run(
                [rg, '--no-config', '--color=never', '--line-number', '--max-count', str(limit),
                 '-e', regex.pattern, '--', '-'],
                input=data, capture_output=True, timeout=3,
            )
            if result.returncode == 1:
                return [], 'rg'
            if result.returncode == 0:
                return [int(line.split(b':', 1)[0]) - 1 for line in result.stdout.split(b'\n') if line], 'rg'
        except (OSError, ValueError, subprocess.TimeoutExpired):
            pass
    from itertools import islice
    return list(islice((index for index, line in enumerate(lines) if regex.search(line)), limit)), 'python'


def search_files(files, project_id, *, path, glob, pattern, context, limit, cancelled):
    if not 0 <= context <= 5 or not 1 <= limit <= 200 or not 1 <= len(pattern) <= 1000:
        raise APIError('검색 패턴 또는 결과 범위를 확인하세요.')
    try:
        regex = re.compile(pattern)
    except re.error as exc:
        raise APIError('정규식을 확인하세요.') from exc
    rg = shutil.which('rg')
    results, engines, budget = [], set(), 7400
    for name in paths(files, project_id, path, glob):
        if cancelled():
            break
        try:
            target = files.path(project_id, name)
            if target.stat().st_size > MAX_FILE:
                continue
            with target.open('rb') as stream:
                data = stream.read(MAX_FILE + 1)
            if len(data) > MAX_FILE or b'\0' in data:
                continue
            text = data.decode('utf-8-sig').replace('\r\n', '\n')
        except (OSError, UnicodeError, APIError):
            continue
        lines = text.split('\n')
        indexes, engine = find_lines(rg, regex, text.encode(), lines, limit - len(results) + 1)
        engines.add(engine)
        for index in indexes:
            first = max(0, index - context)
            value = {'path': redact(name), 'line': index + 1, 'start_line': first + 1,
                     'lines': [redact(line)[:500] for line in lines[first:index + context + 1]]}
            budget = append_result(results, value, limit, budget)
            if budget < 0:
                return {'matches': results, 'truncated': True, 'engines': sorted(engines)}
    return {'matches': results, 'truncated': False, 'engines': sorted(engines)}
