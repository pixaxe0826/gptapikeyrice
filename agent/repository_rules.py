"""Load root and path-scoped repository instructions through Files."""
from pathlib import Path

from provider import APIError
from .files import redact

NAMES = ('CLAUDE.md', 'AGENTS.md')
MAX_RULE_CHARS = 1800


def load(files, project_id, path='.'):
    root = files.path(project_id, '.', directory=True)
    target = files.path(project_id, path, directory=True)
    folder = target if target.is_dir() else target.parent
    found = {}
    for directory in (folder, *folder.parents):
        if not directory.is_relative_to(root):
            break
        for name in NAMES:
            if name in found:
                continue
            candidate = (directory / name).relative_to(root).as_posix()
            try:
                rule = files.path(project_id, candidate)
                if not rule.is_file():
                    continue
                with rule.open('rb') as stream:
                    data = stream.read(MAX_RULE_CHARS + 1)
                body = redact(data[:MAX_RULE_CHARS].decode('utf-8-sig', errors='ignore'))
            except (APIError, OSError):
                continue
            found[name] = {'path': candidate, 'text': body, 'truncated': len(data) > MAX_RULE_CHARS}
        if len(found) == len(NAMES):
            break
    return sorted(found.values(), key=lambda rule: rule['path'].count('/'))


def observe(store, run, rules):
    seen = run.setdefault('repository_rules_seen', {})
    new = [rule for rule in rules if rule['path'] not in seen]
    if new:
        seen.update({rule['path']: run.get('step', 0) for rule in new})
        store.event(run['id'], 'repository_rules.loaded', {
            'paths': [{'path': rule['path'], 'truncated': rule['truncated']} for rule in new],
        })
    return new
