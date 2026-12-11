"""Create a durable isolated project for an explicitly requested headless task."""
import os
from pathlib import Path
from uuid import uuid4

from provider import APIError
from .files import SECRET_FILENAMES, SECRET_SUFFIXES, redact
from .store import encode


def create(router, source, branch, *, private_id=None):
    source_id=source['id']
    if source['config']['backend']!='local':
        raise APIError('작업 worktree를 만들려면 로컬 Git 프로젝트를 선택하세요.',409)
    git=router.git
    branch=git.ref(branch or 'gpt-local/task-'+uuid4().hex[:12])
    run_id='worktree:'+uuid4().hex
    with git.lock:
        head=git.call(source_id,run_id,['rev-parse','--verify','HEAD'])
        if head['exit_code']!=0:
            raise APIError('커밋이 있는 Git 저장소에서 worktree를 만드세요.',409)
        project=router.projects.create(source['name'][:70]+' · '+branch[:45],
                                       description=source['description'],instructions=source['instructions'],
                                       project_id=private_id,listed=private_id is None)
        options=['-c','core.hooksPath='+os.devnull,'-c','core.fsmonitor=false'] if private_id else []
        created=git.call(source_id,run_id,[*options,'worktree','add','-b',branch,project['root'],head['stdout'].strip()],
                         internal=private_id is not None)
        if created['exit_code']!=0:
            path=Path(project['root'])
            if path.is_dir() and not any(path.iterdir()):
                path.rmdir()
                with router.store.connect() as db:
                    db.execute('DELETE FROM project_details WHERE project_id=?',(project['id'],))
                    db.execute('DELETE FROM projects WHERE id=?',(project['id'],))
            raise APIError('Git worktree를 만들지 못했습니다: '+created['stderr'][-600:],409)
        config=source['config'] | {'managed':True,'git_directory':'.','parent_project_id':source_id}
        with router.store.connect() as db:
            db.execute('UPDATE projects SET config=? WHERE id=?',(encode(config),project['id']))
        return router.projects.get(project['id']), {'branch':branch,'base_commit':head['stdout'].strip(),'source_project_id':source_id}


def result(router, run):
    metadata=run['config'].get('worktree')
    if not metadata:
        return None
    project_id, run_id=run['project_id'],'worktree-report:'+run['id']
    git=router.git
    base=metadata['base_commit']
    if router.projects.get(project_id)['config']['backend']!='local':
        return dict(metadata,error='The worktree uses linked host Git metadata.')
    try:
        status=git.call(project_id,run_id,['-c','core.fsmonitor=false','status','--short','--branch'])
        patterns=('.git','.env.*',*SECRET_FILENAMES,*('*'+suffix for suffix in SECRET_SUFFIXES))
        excludes=[f':(exclude,glob,icase)**/{pattern}{suffix}' for pattern in patterns for suffix in ('','/**')]
        diff=git.call(project_id,run_id,['-c','core.fsmonitor=false','diff','--no-ext-diff','--no-textconv',base,'--',*excludes])
        return dict(metadata,status=redact(status['stdout']),diff=redact(diff['stdout']),
                    diff_command_id=diff['id'],diff_exit_status=diff['exit_code'])
    except (APIError,OSError) as exc:
        return dict(metadata,error=redact(getattr(exc,'message',str(exc))))
