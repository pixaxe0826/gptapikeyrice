"""Execution boundary. LocalBackend runs with the current OS user's trust."""
class LocalBackend:
    name='local'
    isolation='trusted-user-process'
    def __init__(self,files,processes,browser):self.files=files;self.processes=processes;self.browser=browser
    def read(self,project_id,**args):return self.files.read(project_id,**args)
    def write(self,project_id,run_id=None,**args):return self.files.write(project_id,run_id=run_id,**args)
    def exec(self,project_id,run_id,**args):return self.processes.start(project_id,run_id,**args)
    def poll(self,command_id,wait_seconds=0):return self.processes.poll(command_id,wait_seconds)
    def cancel(self,run_id):return self.processes.cancel_run(run_id)
    def artifact(self,artifact_id):return self.browser.artifact(artifact_id)


class ContainerBackend(LocalBackend):
    name = 'container'
    isolation = 'container-project-mount'

    @staticmethod
    def engine():
        import shutil
        return shutil.which('docker') or shutil.which('podman')

    def exec(self, project_id, run_id, argv, cwd='.', timeout_seconds=120, background=False, wait_seconds=None, *, internal=False):
        import os
        from pathlib import Path
        import subprocess
        from uuid import uuid4
        from provider import APIError
        from .processes import environment

        project = self.files.projects.get(project_id)
        if not project['config']['commands']:
            raise APIError('이 프로젝트의 명령 실행이 꺼져 있습니다.', 403)
        root = Path(project['root']).resolve()
        workdir = self.files.path(project_id, cwd, directory=True)
        if not workdir.is_dir():
            raise APIError('작업 폴더가 없습니다.', 404)
        engine = self.engine()
        if not engine:
            raise APIError('컨테이너 실행에는 접근 가능한 Docker 또는 Podman이 필요합니다.', 503)
        if ',' in str(root):
            raise APIError('컨테이너 마운트 경로에 쉼표를 사용할 수 없습니다.')
        name = 'gpt-local-' + uuid4().hex
        network = 'bridge' if project['config']['internet'] else 'none'
        mount = 'type=bind,source='+str(root)+',target=/workspace'
        container_cwd = '/workspace/' + workdir.relative_to(root).as_posix()
        flags = ['run','--rm','--name',name,'--init','--cap-drop=ALL','--security-opt=no-new-privileges',
                 '--network',network,'--mount',mount,'--workdir',container_cwd]
        if hasattr(os,'getuid'):
            if Path(engine).stem == 'podman':
                flags.extend(('--userns','keep-id'))
            flags.extend(('--user',str(os.getuid())+':'+str(os.getgid())))
        image = project['config'].get('container_image','python:3.12-bookworm')

        def remove():
            try:
                subprocess.run([engine,'rm','--force',name],env=environment(),stdin=subprocess.DEVNULL,
                               stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL,timeout=8)
            except (OSError,subprocess.TimeoutExpired):
                pass

        return self.processes.start(project_id,run_id,argv,cwd,timeout_seconds,background,wait_seconds=wait_seconds,
                                    executable_prefix=[engine,*flags,'--pull=never','--entrypoint','',image],
                                    cleanup=remove, internal=internal)

    def shell(self, project_id, run_id, script, **args):
        return self.exec(project_id,run_id,['bash','-c',script],**args)


class SandboxBackend(LocalBackend):
    name = 'sandbox'
    isolation = 'bubblewrap-project-mount'

    def exec(self, project_id, run_id, argv, cwd='.', timeout_seconds=120, background=False, wait_seconds=None, *, internal=False):
        from pathlib import Path
        from provider import APIError
        from .sandbox import availability, command_prefix, layout

        project = self.files.projects.get(project_id)
        if not project['config']['commands']:
            raise APIError('이 프로젝트의 명령 실행이 꺼져 있습니다.', 403)
        engine, reason = availability()
        if not engine:
            raise APIError(reason, 503)
        root = Path(project['root']).resolve()
        workdir = self.files.path(project_id, cwd, directory=True)
        mount_layout = layout(root, self.files.projects.private, project['config']['sandbox_read_paths'])
        command = command_prefix(engine, workdir, internet=project['config']['internet'], mount_layout=mount_layout)
        result = self.processes.start(project_id, run_id, argv, cwd, timeout_seconds, background,
                                      wait_seconds=wait_seconds, executable_prefix=command, internal=internal)
        return dict(result, sandbox_mounts=[mount.info() for mount in mount_layout[0]])

    def shell(self, project_id, run_id, script, **args):
        return self.exec(project_id, run_id, ['bash', '-c', script], **args)


class Backends:
    def __init__(self, files, processes, browser):
        self.local = LocalBackend(files,processes,browser)
        self.container = ContainerBackend(files,processes,browser)
        self.sandbox = SandboxBackend(files,processes,browser)

    def for_project(self, project_id):
        config=self.local.files.projects.get(project_id)['config']
        return {'local':self.local, 'container':self.container, 'sandbox':self.sandbox}[config['backend']]

    def status(self, project_id):
        from pathlib import Path
        from provider import APIError
        from .sandbox import HOME, layout

        projects = self.local.files.projects
        project = projects.get(project_id)
        settings = project['config']
        backend = self.for_project(project_id)
        result = dict(self.describe(settings), backend=backend.name, isolation=backend.isolation)
        if backend.name == 'sandbox' and result['available']:
            try:
                mounts, search = layout(Path(project['root']).resolve(), projects.private,
                                        settings['sandbox_read_paths'])
            except APIError as exc:
                result.update(available=False, sandbox_reason=exc.message)
            else:
                result.update(sandbox_mounts=[mount.info() for mount in mounts],
                              sandbox_path=search, sandbox_home=str(HOME))
        return result

    def describe(self, settings):
        from .sandbox import availability
        engine = self.container.engine()
        bwrap, reason = availability()
        backend = settings['backend']
        return {'container_engine':engine, 'sandbox_available':bool(bwrap), 'sandbox_reason':reason,
                'available':bool({'local':True, 'container':engine, 'sandbox':bwrap}[backend]),
                'network_isolated':backend in ('sandbox','container') and not settings['internet']}


def validate_image(image):
    import re
    from provider import APIError
    if not isinstance(image,str) or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9._:/@-]{0,254}',image):
        raise APIError('컨테이너 이미지 이름을 확인하세요.')
    return image
