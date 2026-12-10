"""Ordered policy for model tool calls. Existing hard project limits still apply."""
from fnmatch import fnmatchcase
from pathlib import Path
import re

from provider import APIError
from secure_backends import private_write
from .files import redact
from .store import encode
import json


class PermissionDenied(APIError):
    def __init__(self, message):
        super().__init__(message, 403)

PLAN_TOOLS = frozenset({
    'load_tools', 'list_files', 'read_file', 'read_document', 'glob_files', 'search_files',
    'repository_rules', 'update_plan', 'list_evidence', 'get_evidence', 'finish_answer',
    'finish_with_decisions', 'verify_local_citations', 'fetch_url', 'web_search',
    'memory_search', 'read_chat', 'search_chats', 'load_skill',
    'github_list_repos', 'github_search_repos', 'github_read_file', 'github_read_tree',
    'github_list_prs', 'github_read_pr', 'github_comments', 'github_reviews', 'github_checks',
})


def rules(value):
    if not isinstance(value, list) or len(value) > 100:
        raise APIError('권한 규칙은 최대 100개입니다.')
    for rule in value:
        if (not isinstance(rule, dict) or set(rule) - {'decision', 'tool', 'command', 'arguments'}
                or rule.get('decision') not in ('allow', 'ask', 'deny') or not isinstance(rule.get('tool'), str)):
            raise APIError('권한 규칙의 도구 패턴과 결정을 확인하세요.')
        if any(not isinstance(v, str) or not 1 <= len(v) <= 500 or redact(v) != v for v in rule.values()):
            raise APIError('권한 패턴은 비밀값이 없는 1~500자 문자열이어야 합니다.')
    return value


class Policy:
    def __init__(self, directory):
        self.path = Path(directory) / 'permission-rules.json'

    def global_rules(self):
        try:
            return rules(json.loads(self.path.read_text(encoding='utf-8')))
        except FileNotFoundError:
            return []
        except (OSError, ValueError) as exc:
            raise APIError('전역 권한 규칙을 읽지 못했습니다.', 503) from exc

    def save(self, value):
        value = rules(value)
        private_write(self.path, encode(value).encode())
        return value

    @staticmethod
    def plan_allows(name):
        return name in PLAN_TOOLS or name.startswith('mcp__')

    def decision(self, name, args, project, fallback):
        script, argv = args.get('script'), args.get('argv')
        command = script if isinstance(script, str) else ' '.join(str(arg) for arg in argv) if isinstance(argv, list) else ''
        arguments = json.dumps(args, sort_keys=True, ensure_ascii=False, separators=(',', ':'))
        for group in (project.get('permission_rules', []), self.global_rules()):
            for rule in group:
                if (fnmatchcase(name, rule['tool']) and fnmatchcase(command, rule.get('command', '*'))
                        and fnmatchcase(arguments, rule.get('arguments', '*'))):
                    return rule['decision']
        return fallback() if callable(fallback) else fallback


def looks_like_push(name, args):
    if name == 'run_command':
        argv = args['argv']
        if argv and re.search(r'(?:^|[/\\])git(?:\.exe)?$', argv[0], re.I):
            return 'push' in argv[1:]
    command = args.get('script') or ' '.join(args.get('argv', []))
    return bool(re.search(r'\bgit\s+(?:-[^\s]+\s+)*push\b', command, re.I))
