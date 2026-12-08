"""Configuration shared by project and plugin lifecycle hooks."""
from provider import APIError
from .checks import validate_command

PHASES = ('pre_tool', 'post_tool', 'before_finish')


def validate_hooks(value):
    if not isinstance(value,dict) or set(value) - set(PHASES):
        raise APIError('훅 단계는 pre_tool, post_tool, before_finish입니다.')
    result = {}
    for phase, hooks in value.items():
        if not isinstance(hooks,list) or len(hooks)>20:
            raise APIError('훅 단계별 명령은 최대 20개입니다.')
        result[phase] = []
        for hook in hooks:
            if not isinstance(hook, dict) or set(hook) - {'tool','argv','command','arguments','timeout_seconds'}:
                raise APIError('훅 설정을 확인하세요.')
            argv = validate_command(hook.get('argv'))
            tool, command, arguments = (hook.get(key,'*') for key in ('tool','command','arguments'))
            timeout = hook.get('timeout_seconds',30)
            if not argv or type(timeout) is not int or not 1<=timeout<=120 or any(
                    not isinstance(pattern,str) or not 1<=len(pattern)<=500 for pattern in (tool,command,arguments)):
                raise APIError('훅 도구 패턴, 명령 또는 시간 한도를 확인하세요.')
            result[phase].append({'tool':tool,'command':command,'arguments':arguments,
                                  'argv':argv,'timeout_seconds':timeout})
    return result
