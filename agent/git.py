"""Git operations scoped to a selected project and explicit paths."""
import re
import hashlib
import threading
from pathlib import Path
from urllib.parse import urlsplit

from provider import APIError


class Git:
    def __init__(self,processes,files):self.processes=processes;self.files=files;self.lock=threading.RLock()

    def call(self,project_id,run_id,args,credential_url=None,*,internal=False):
        config=self.files.projects.get(project_id)['config']
        backend=getattr(self,'backends',None)
        if backend and backend.for_project(project_id).name=='container':
            result=backend.container.exec(project_id,run_id,['git',*args],cwd=config.get('git_directory','.'),timeout_seconds=120,internal=internal)
        else:
            github=getattr(self,'github',None)
            credential_env=github.credential_env(credential_url) if github and credential_url else {}
            result=self.processes.start(project_id,run_id,['git',*args],cwd=config.get('git_directory','.'),timeout_seconds=120,enforce_policy=True,credential_env=credential_env,internal=internal)
        while not result['finished']:result=self.processes.poll(result['id'],2)
        return result

    @staticmethod
    def ref(value):
        if not isinstance(value,str) or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9._/-]{0,180}',value) or '..' in value or '@{' in value or value.endswith(('/','.lock','.')):
            raise APIError('Git remote·브랜치 이름을 확인하세요.')
        return value

    def require_network(self,project_id):
        if not self.files.projects.get(project_id)['config']['internet']:raise APIError('프로젝트 인터넷 연결이 꺼져 있습니다.',403)

    def push_scope(self,project_id,run_id,args):
        remote=self.ref(args['remote']);branch=self.ref(args['branch'])
        result=self.call(project_id,run_id,['remote','get-url','--push',remote],internal=True)
        if result['exit_code']!=0:raise APIError('push 원격 저장소를 확인하세요.')
        return {'remote':remote,'branch':branch,'remote_hash':hashlib.sha256(result['stdout'].strip().encode()).hexdigest()}

    def allow_push(self,project_id,run_id,args,remember=False):
        project=self.files.projects.get(project_id);config=project['config'];scope=self.push_scope(project_id,run_id,args)
        if remember or (config['git_push'] and not config.get('git_push_scope')):
            config.update(git_push=True,git_push_scope=scope)
            from .store import encode
            with self.files.store.connect() as db:db.execute('UPDATE projects SET config=? WHERE id=?',(encode(config),project_id))
            return True
        return bool(config['git_push'] and config.get('git_push_scope')==scope)

    def credential_url(self,project_id,run_id,remote,push=False):
        if not getattr(self,'github',None) or not self.github.available():
            return None
        argv=['remote','get-url']
        if push:argv.append('--push')
        result=self.call(project_id,run_id,[*argv,remote],internal=True)
        return result['stdout'].strip() if result['exit_code']==0 else None

    def status(self,project_id,run_id):
        probe = self.call(project_id,run_id,['rev-parse','--show-prefix'],internal=True)
        status = {'repository': False, 'status': probe['status'], 'exit_code': probe['exit_code'],
                  'branch': None, 'head': None, 'summary': '', 'remotes': '', 'remote_names': [], 'stderr': ''}
        if probe['exit_code'] != 0:
            if 'not a git repository' not in probe['stderr'].lower():
                status['stderr'] = probe['stderr']
            return status
        if probe['stdout'].strip():
            return status
        worktree = self.call(project_id,run_id,['status','--short','--branch'],internal=True)
        head = self.call(project_id,run_id,['rev-parse','HEAD'],internal=True)
        branch = self.call(project_id,run_id,['symbolic-ref','--quiet','--short','HEAD'],internal=True)
        remote = self.call(project_id,run_id,['remote','-v'],internal=True)
        status.update(repository=True, status=worktree['status'], exit_code=worktree['exit_code'],
                      summary=worktree['stdout'], stderr=worktree['stderr'],
                      head=head['stdout'].strip() if head['exit_code']==0 else None,
                      branch=branch['stdout'].strip() if branch['exit_code']==0 else None,
                      remotes=re.sub(r'https?://[^\s/@]+@','https://[REDACTED]@',remote['stdout']),
                      remote_names=list(dict.fromkeys(line.split()[0] for line in remote['stdout'].splitlines() if line.strip())))
        return status

    def execute(self,name,args,run):
        project_id=run['project_id'];run_id=run['id']
        with self.lock:
            if name=='git_status':return self.status(project_id,run_id)
            if name=='git_diff':return self.call(project_id,run_id,['diff','--stat'] if args.get('stat') else ['diff','--no-ext-diff'])
            if name=='git_log':return self.call(project_id,run_id,['log','-10','--oneline','--decorate'])
            if name=='git_init':return self.call(project_id,run_id,['init','-b',self.ref(args['branch'])])
            if name=='git_clone':
                self.require_network(project_id)
                url=args['url']
                if not isinstance(url,str) or len(url)>2000 or url.startswith('-') or any(c in url for c in ('\r','\n','\0')):raise APIError('저장소 주소를 확인하세요.')
                parsed=urlsplit(url)
                if parsed.scheme in ('http','https') and (parsed.username or parsed.password):raise APIError('인증 정보가 포함된 저장소 URL은 사용할 수 없습니다.')
                target=self.files.path(project_id,args['directory'],True)
                if target.exists() and any(target.iterdir()):raise APIError('clone 대상 폴더가 비어 있지 않습니다.',409)
                project_root=Path(self.files.projects.get(project_id)['root'])
                if self.files.projects.get(project_id)['config']['backend']=='container':
                    destination='/workspace/'+target.relative_to(project_root).as_posix()
                else:destination=str(target)
                result=self.call(project_id,run_id,['clone','--',url,destination],credential_url=url)
                if result['exit_code']==0:
                    project=self.files.projects.get(project_id)
                    project['config']['git_directory']=target.relative_to(Path(project['root'])).as_posix()
                    from .store import encode
                    with self.files.store.connect() as db:db.execute('UPDATE projects SET config=? WHERE id=?',(encode(project['config']),project_id))
                    result['repository_directory']=project['config']['git_directory']
                return result
            if name in ('git_fetch','git_pull'):
                self.require_network(project_id);remote=self.ref(args['remote']);branch=self.ref(args['branch'])
                if name=='git_pull':
                    dirty=self.call(project_id,run_id,['status','--porcelain'],internal=True)
                    if dirty['stdout'].strip():raise APIError('미커밋 변경을 보존하기 위해 pull을 중단했습니다. 먼저 변경을 확인하세요.',409)
                url=self.credential_url(project_id,run_id,remote)
                return self.call(project_id,run_id,['fetch',remote,branch] if name=='git_fetch' else ['pull','--ff-only',remote,branch],credential_url=url)
            if name=='git_commit':
                message=args['message']
                if not isinstance(message,str) or not message.strip() or len(message)>4000:raise APIError('커밋 메시지를 확인하세요.')
                paths=args['paths']
                if not isinstance(paths,list) or not paths or len(paths)>300:raise APIError('커밋할 파일을 선택하세요.')
                expanded=[]
                for path in paths:
                    target=self.files.path(project_id,path,True)
                    if target.is_dir():
                        expanded.extend(e['path'] for e in self.files.listing(project_id,path)['files'] if e['type']=='file')
                    else:expanded.append(target.relative_to(Path(self.files.projects.get(project_id)['root'])).as_posix())
                paths=list(dict.fromkeys(expanded))
                if not paths:raise APIError('커밋할 파일이 없습니다.')
                project=self.files.projects.get(project_id)
                repo_root=(Path(project['root'])/project['config'].get('git_directory','.')).resolve()
                try:paths=[str((Path(project['root'])/path).resolve().relative_to(repo_root)).replace('\\','/') for path in paths]
                except ValueError:raise APIError('선택한 저장소 밖의 파일은 커밋할 수 없습니다.') from None
                stage=self.call(project_id,run_id,['add','--',*paths],internal=True)
                if stage['exit_code']!=0:return stage
                return self.call(project_id,run_id,['commit','--only','-m',message,'--',*paths])
            if name=='git_push':
                self.require_network(project_id);remote=self.ref(args['remote']);branch=self.ref(args['branch'])
                head=self.call(project_id,run_id,['rev-parse','HEAD'],internal=True)['stdout'].strip()
                if head!=args['expected_head']:raise APIError('승인 기준 HEAD가 변경됐습니다. Git 상태를 다시 확인하세요.',409)
                url=self.credential_url(project_id,run_id,remote,push=True)
                return self.call(project_id,run_id,['push','--porcelain',remote,'HEAD:refs/heads/'+branch],credential_url=url)
            if name=='git_worktree':
                if self.files.projects.get(project_id)['config']['backend']=='container':
                    raise APIError('연결된 Git worktree는 호스트 Git 저장소를 참조합니다. 로컬 실행 프로젝트에서 worktree를 만드세요.',409)
                branch=self.ref(args['branch'])
                project=self.files.projects.create('작업 브랜치 '+branch)
                result=self.call(project_id,run_id,['worktree','add','-b',branch,project['root']])
                return {'command':result,'project':project,'note':'새 채팅에서 이 프로젝트를 선택해 독립적으로 작업할 수 있습니다.'}
            raise APIError('지원하지 않는 Git 작업입니다.')
