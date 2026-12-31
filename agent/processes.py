"""Owned subprocess groups, bounded logs and durable command receipts."""
import ctypes
from ctypes import wintypes
import json
import locale
import os
from pathlib import Path
import re
import shutil
import signal
import subprocess
import threading
import time
from uuid import uuid4

from provider import APIError
from .files import redact
from .store import encode, now
from runtime_paths import external_environment

LOG_LIMIT=50_000_000
FOREGROUND_WAIT_SECONDS=60
MAX_POLL_SECONDS=60

def decode_output(data):
    try:return data.decode('utf-8-sig')
    except UnicodeDecodeError:return data.decode(locale.getencoding() if os.name=='nt' else 'utf-8',errors='replace')


class WindowsJob:
    """Closing this handle kills only descendants assigned to this job."""
    def __init__(self, process):
        self.handle=None
        if os.name!='nt':return
        class IO(ctypes.Structure):_fields_=[(k,ctypes.c_ulonglong) for k in ('ReadOperationCount','WriteOperationCount','OtherOperationCount','ReadTransferCount','WriteTransferCount','OtherTransferCount')]
        class Basic(ctypes.Structure):
            _fields_=[('PerProcessUserTimeLimit',ctypes.c_longlong),('PerJobUserTimeLimit',ctypes.c_longlong),('LimitFlags',wintypes.DWORD),
                      ('MinimumWorkingSetSize',ctypes.c_size_t),('MaximumWorkingSetSize',ctypes.c_size_t),('ActiveProcessLimit',wintypes.DWORD),
                      ('Affinity',ctypes.c_size_t),('PriorityClass',wintypes.DWORD),('SchedulingClass',wintypes.DWORD)]
        class Extended(ctypes.Structure):
            _fields_=[('BasicLimitInformation',Basic),('IoInfo',IO),('ProcessMemoryLimit',ctypes.c_size_t),('JobMemoryLimit',ctypes.c_size_t),
                      ('PeakProcessMemoryUsed',ctypes.c_size_t),('PeakJobMemoryUsed',ctypes.c_size_t)]
        kernel=ctypes.WinDLL('kernel32',use_last_error=True);self.kernel=kernel
        kernel.CreateJobObjectW.argtypes=[ctypes.c_void_p,wintypes.LPCWSTR];kernel.CreateJobObjectW.restype=wintypes.HANDLE
        kernel.SetInformationJobObject.argtypes=[wintypes.HANDLE,ctypes.c_int,ctypes.c_void_p,wintypes.DWORD];kernel.SetInformationJobObject.restype=wintypes.BOOL
        kernel.AssignProcessToJobObject.argtypes=[wintypes.HANDLE,wintypes.HANDLE];kernel.AssignProcessToJobObject.restype=wintypes.BOOL
        kernel.TerminateJobObject.argtypes=[wintypes.HANDLE,wintypes.UINT];kernel.TerminateJobObject.restype=wintypes.BOOL
        kernel.CloseHandle.argtypes=[wintypes.HANDLE];kernel.CloseHandle.restype=wintypes.BOOL
        handle=kernel.CreateJobObjectW(None,None)
        if not handle:return
        info=Extended();info.BasicLimitInformation.LimitFlags=0x2000
        if not kernel.SetInformationJobObject(handle,9,ctypes.byref(info),ctypes.sizeof(info)) or not kernel.AssignProcessToJobObject(handle,wintypes.HANDLE(int(process._handle))):
            kernel.CloseHandle(handle);return
        self.handle=handle
    def terminate(self):
        if self.handle:self.kernel.TerminateJobObject(self.handle,1)
    def close(self):
        if self.handle:self.kernel.CloseHandle(self.handle);self.handle=None


def environment():
    result={k:v for k,v in external_environment().items() if not re.search(r'(?:API.?KEY|TOKEN|SECRET|PASSWORD)',k,re.I)}
    result.update(PYTHONUTF8='1',PYTHONIOENCODING='utf-8',NO_COLOR='1',GIT_TERMINAL_PROMPT='0',GCM_INTERACTIVE='Never')
    return result


class Processes:
    def __init__(self, store, files):
        self.store=store;self.files=files;self.lock=threading.RLock();self.owned={};self.cancelled_runs=set()
        self.logs=store.directory/'logs';self.logs.mkdir(exist_ok=True)
        with store.connect() as db:
            db.execute('''CREATE TABLE IF NOT EXISTS processes(
                id TEXT PRIMARY KEY,run_id TEXT,project_id TEXT,argv TEXT,cwd TEXT,status TEXT,pid INTEGER,
                stdout_path TEXT,stderr_path TEXT,exit_code INTEGER,started_at TEXT,ended_at TEXT,note TEXT)''')
            db.execute('CREATE TABLE IF NOT EXISTS process_visibility (id TEXT PRIMARY KEY, internal INTEGER NOT NULL)')
            db.execute("UPDATE processes SET status='lost',note='서버 재시작으로 프로세스 상태가 손실됐습니다.' WHERE status='running'")

    def start(self, project_id, run_id, argv, cwd='.', timeout_seconds=120, background=False, enforce_policy=True,wait_seconds=None,executable_prefix=None,cleanup=None,credential_env=None,internal=False):
        project=self.files.projects.get(project_id)
        if enforce_policy and not project['config']['commands']:raise APIError('이 프로젝트의 명령 실행이 꺼져 있습니다.',403)
        if not isinstance(argv,list) or not 1<=len(argv)<=200 or any(not isinstance(a,str) or '\0' in a or len(a)>100000 for a in argv):raise APIError('실행할 명령 인자를 확인하세요.')
        if type(timeout_seconds) is not int or not 0<=timeout_seconds<=7200:raise APIError('명령 시간 한도를 확인하세요.')
        if wait_seconds is not None and (type(wait_seconds) is not int or not 0<=wait_seconds<=60):raise APIError('명령 조회 대기는 0~60초입니다.')
        workdir=self.files.path(project_id,cwd,True)
        if not workdir.is_dir():raise APIError('작업 폴더가 없습니다.',404)
        executable=executable_prefix[0] if executable_prefix else shutil.which(argv[0])
        if not executable:raise APIError('실행 파일이 없습니다: '+argv[0])
        actual=[*executable_prefix,*argv] if executable_prefix else [executable,*argv[1:]]
        if os.name=='nt' and executable.lower().endswith(('.cmd','.bat')):
            if any(re.search(r'[\r\n&|<>^%!"()]',a) for a in argv[1:]) or re.search(r'[%!\r\n"]',executable):raise APIError('배치 명령의 특수 문자는 shell_script 도구를 사용하세요.')
            # cmd.exe uses its own /s /c quoting. Passing a Python argv list here
            # adds backslash-escaped quotes that cmd treats as literal characters.
            actual=subprocess.list2cmdline([os.environ.get('COMSPEC','cmd.exe')])+' /d /s /c "'+subprocess.list2cmdline(actual)+'"'
        command_id=str(uuid4());stdout_path=self.logs/(command_id+'.out.log');stderr_path=self.logs/(command_id+'.err.log')
        stdout_path.touch();stderr_path.touch()
        env=environment()
        credential_env=credential_env or {}
        if credential_env:
            env={key:value for key,value in env.items() if not key.startswith(('GIT_TRACE','GIT_CONFIG_'))
                 and key!='GIT_SSL_NO_VERIFY'}
            env.update(credential_env)
        kwargs={'cwd':str(workdir),'env':env,'stdin':subprocess.DEVNULL,'stdout':subprocess.PIPE,'stderr':subprocess.PIPE}
        if os.name=='nt':kwargs['creationflags']=subprocess.CREATE_NO_WINDOW|subprocess.CREATE_NEW_PROCESS_GROUP
        else:kwargs['start_new_session']=True
        with self.store.connect() as db:
            db.execute('INSERT INTO processes VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)',
                (command_id,run_id,project_id,encode([redact(a) for a in argv]),str(workdir),'prepared',None,str(stdout_path),str(stderr_path),None,now(),None,''))
            db.execute('INSERT INTO process_visibility VALUES (?, ?)',(command_id, int(internal)))
        with self.lock:
            if run_id in self.cancelled_runs:raise APIError('이미 중단된 작업입니다.')
        from runtime_paths import external_popen
        try:process=external_popen(actual,**kwargs)
        except OSError:
            with self.store.connect() as db:db.execute("UPDATE processes SET status='failed',note=? WHERE id=?",('프로세스를 시작하지 못했습니다.',command_id))
            raise APIError('명령을 시작하지 못했습니다.') from None
        job=WindowsJob(process)
        record={'process':process,'job':job,'done':threading.Event(),'bytes':0,'truncated':False,'reason':None,'threads':[],'cleanup':cleanup,
                'log_secret':credential_env.get('GPT_LOCAL_GITHUB_CREDENTIAL','').encode()}
        with self.lock:self.owned[command_id]=record
        with self.store.connect() as db:db.execute("UPDATE processes SET status='running',pid=? WHERE id=?",(process.pid,command_id))
        for pipe,path in [(process.stdout,stdout_path),(process.stderr,stderr_path)]:
            thread=threading.Thread(target=self._drain,args=(record,pipe,path),daemon=True);thread.start();record['threads'].append(thread)
        threading.Thread(target=self._monitor,args=(command_id,record,timeout_seconds or (0 if background else 120)),daemon=True).start()
        with self.lock:cancelled=run_id in self.cancelled_runs
        if cancelled:self.stop(command_id)
        if not background:record['done'].wait(FOREGROUND_WAIT_SECONDS if wait_seconds is None else wait_seconds)
        return self.result(command_id)

    def _drain(self,record,pipe,path):
        try:
            with path.open('ab') as output:
                carry=b''
                token=record['log_secret']
                while True:
                    part=pipe.read1(8192)
                    if token:
                        combined=carry+part
                        split=max(0,len(combined)-len(token)+1) if part else len(combined)
                        pieces=[]
                        index=0
                        while (found:=combined.find(token,index))>=0 and found<split:
                            pieces.extend((combined[index:found],b'[REDACTED_GIT_TOKEN]'))
                            index=found+len(token)
                        end=max(index,split)
                        pieces.append(combined[index:end])
                        carry=combined[end:]
                        safe_part=b''.join(pieces)
                    else:safe_part=part
                    if not part and not safe_part:break
                    with self.lock:
                        remaining=max(0,LOG_LIMIT-record['bytes'])
                        record['bytes']+=min(remaining,len(safe_part));record['truncated']|=len(safe_part)>remaining
                    if remaining:output.write(safe_part[:remaining]);output.flush()
        finally:pipe.close()

    def _monitor(self,command_id,record,timeout):
        process=record['process']
        try:process.wait(timeout=timeout or None)
        except subprocess.TimeoutExpired:
            self.stop(command_id,'timed_out');process.wait()
        finally:
            if record['cleanup']:record['cleanup']()
            # End detached descendants before joining their inherited output pipes.
            with self.lock:record['job'].close()
            for thread in record['threads']:thread.join(3)
            record['log_secret']=b''
            reason=record['reason'];status=reason or ('completed' if process.returncode==0 else 'failed')
            note='일부 로그가 한도를 초과해 잘렸습니다.' if record['truncated'] else ''
            with self.store.connect() as db:db.execute('UPDATE processes SET status=?,exit_code=?,ended_at=?,note=? WHERE id=?',
                (status,process.returncode,now(),note,command_id))
            record['done'].set()

    def stop(self,command_id,reason='cancelled'):
        with self.lock:record=self.owned.get(command_id)
        if not record:return self.result(command_id)
        if record['done'].is_set():return self.result(command_id)
        record['reason']=reason;process=record['process']
        with self.lock:
            job_bound=bool(record['job'].handle)
            if job_bound:record['job'].terminate()
        if not job_bound and process.poll() is None:
            try:
                if os.name=='nt':
                    subprocess.run(['taskkill.exe','/PID',str(process.pid),'/T','/F'],stdin=subprocess.DEVNULL,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL,creationflags=subprocess.CREATE_NO_WINDOW,timeout=10)
                else:os.killpg(process.pid,signal.SIGTERM)
            except (OSError,subprocess.TimeoutExpired):
                if process.poll() is None:process.kill()
        return self.result(command_id)

    def result(self,command_id):
        with self.store.connect() as db:row=db.execute('SELECT * FROM processes WHERE id=?',(command_id,)).fetchone()
        if not row:raise APIError('명령 기록이 없습니다.',404)
        value=dict(row);value['argv']=json.loads(value['argv'])
        for key,label in [('stdout_path','stdout'),('stderr_path','stderr')]:
            path=Path(value.pop(key))
            try:
                with path.open('rb') as stream:
                    stream.seek(max(0,path.stat().st_size-16000));data=stream.read(16000)
                value[label]=redact(decode_output(data))
            except OSError:value[label]=''
        value['command_id']=value['id']
        value['finished']=value['status'] not in ('running','prepared')
        return value

    def poll(self,command_id,wait_seconds=0):
        if type(wait_seconds) is not int or not 0<=wait_seconds<=MAX_POLL_SECONDS:raise APIError('대기 시간은 0~60초입니다.')
        with self.lock:record=self.owned.get(command_id)
        if record and wait_seconds:record['done'].wait(wait_seconds)
        return self.result(command_id)

    def list(self,project_id=None):
        # Older rows did not record provenance. Recognize the exact Git probes
        # the workspace recorded before adding explicit internal markers.
        legacy = (
            ('git','status','--short','--branch'), ('git','rev-parse','HEAD'),
            ('git','remote','-v'), ('git','status','--porcelain'),
            ('git','symbolic-ref','--quiet','--short','HEAD'),
            ('git','remote','get-url','origin'),
        )
        with self.store.connect() as db:
            rows = db.execute(
                '''SELECT p.id FROM processes p LEFT JOIN process_visibility v ON v.id=p.id
                   WHERE (? IS NULL OR p.project_id=?)
                   AND (v.internal = 0 OR (v.id IS NULL
                        AND NOT (p.run_id LIKE 'manual:%' AND p.argv IN (?,?,?,?,?,?))))
                   ORDER BY p.started_at DESC LIMIT 50''',
                (project_id, project_id, *(encode(argv) for argv in legacy)),
            ).fetchall()
        return [self.result(row['id']) for row in rows]

    def cancel_run(self,run_id):
        with self.lock:self.cancelled_runs.add(run_id)
        with self.store.connect() as db:ids=[r['id'] for r in db.execute("SELECT id FROM processes WHERE run_id=? AND status='running'",(run_id,))]
        for command_id in ids:self.stop(command_id)

    def active_for_run(self, run_id):
        """Return latest running (or most recently finished) command with bounded live tails."""
        with self.store.connect() as db:
            row = db.execute(
                """SELECT id FROM processes WHERE run_id=?
                   ORDER BY CASE WHEN status IN ('running','prepared') THEN 0 ELSE 1 END,
                            started_at DESC LIMIT 1""",
                (run_id,),
            ).fetchone()
        if not row:
            return None
        info = self.result(row['id'])
        stdout = info.get('stdout') or ''
        stderr = info.get('stderr') or ''
        return {
            'command_id': info['command_id'],
            'argv': info['argv'][:16],
            'status': info['status'],
            'exit_code': info.get('exit_code'),
            'started_at': info.get('started_at'),
            'ended_at': info.get('ended_at'),
            'finished': info.get('finished', False),
            'stdout_tail': stdout[-2500:],
            'stderr_tail': stderr[-1500:],
        }

    def close(self):
        with self.lock:ids=list(self.owned)
        for command_id in ids:self.stop(command_id)
        for record in list(self.owned.values()):record['done'].wait(5)
