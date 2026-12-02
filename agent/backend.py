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
