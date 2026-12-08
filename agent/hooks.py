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


class Hooks:
    def __init__(self,router):
        self.router=router

    def run(self, phase, tool, args, run, cancelled):
        from fnmatch import fnmatchcase
        from .evidence import clean
        from .policy import looks_like_push
        from .store import encode
        from .transport import Cancelled

        project_id=run['project_id']
        config=self.router.projects.get(project_id)['config']
        command=args.get('script') or ' '.join(args.get('argv',[])) if tool in ('run_command','shell_script') else ''
        hooks=list(config['hooks'].get(phase,[]))
        for plugin in self.router.plugins.effective(project_id):
            hooks.extend(plugin.get('hooks',{}).get(phase,[]))
        receipts=[]
        for hook in hooks:
            if not (fnmatchcase(tool,hook['tool']) and fnmatchcase(command,hook['command'])
                    and fnmatchcase(encode(args),hook['arguments'])):
                continue
            if cancelled():raise Cancelled()
            values={'{tool}':tool}
            for field in ('path','cwd'):
                if isinstance(args.get(field),str):
                    root=self.router.files.path(project_id,'.',directory=True)
                    target=self.router.files.path(project_id,args[field],directory=True)
                    values['{'+field+'}']=target.relative_to(root).as_posix()
            argv=[values.get(token,token) for token in hook['argv']]
            policy_args={'argv':argv,'cwd':'.','trigger_tool':tool}
            fallback='ask' if looks_like_push('run_command',policy_args) and not config['git_push'] else 'allow'
            self.router.authorize('hook:'+phase,policy_args,run,cancelled,fallback)
            self.router.authorize('run_command',policy_args,run,cancelled,fallback)
            runner=self.router.backends.for_project(project_id)
            result=runner.exec(project_id,run['id'],argv=argv,cwd='.',timeout_seconds=hook['timeout_seconds'],background=False)
            while not result['finished'] and not cancelled():
                result=runner.poll(result['id'],wait_seconds=2)
            if cancelled():raise Cancelled()
            count=run.get('hook_sequence',0)+1;run['hook_sequence']=count
            snapshot='[stdout]\n'+result['stdout']+'\n[stderr]\n'+result['stderr']
            evidence=self.router.evidence.save(run,'hook-'+str(count),0,'command',phase+' · '+tool,
                {'phase':phase,'tool':tool,'command_id':result['id'],'exit_code':result['exit_code'],
                 'locator':'Hook exit '+str(result['exit_code'])},snapshot)
            report=clean({'phase':phase,'tool':tool,'exit_code':result['exit_code'],
                          'command_id':result['id'],'evidence':evidence,
                          'stdout':result['stdout'][-900:],'stderr':result['stderr'][-900:]})
            self.router.store.event(run['id'],'hook.result',report)
            receipts.append(report)
            if result['status']!='completed':
                return receipts, report
        return receipts, None
