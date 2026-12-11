"""Native hallucheck jobs. Local checks are offline; AI checks are explicit."""
from dataclasses import asdict
import hashlib
import importlib.util
import json
import os
from pathlib import Path,PureWindowsPath
import queue
import threading
import traceback
from types import SimpleNamespace
from uuid import uuid4
import zipfile

from config import validate_model
from provider import APIError
from .files import redact
from .store import encode,now
from integrations.hallucheck.config import Settings
from integrations.hallucheck.citations import parse_citations_regex
from integrations.hallucheck.local_verifier import run_local_check,LocalLLMJudge
from integrations.hallucheck.local_report import render_local_html
from integrations.hallucheck.openai_backend import OpenAIBackend
from integrations.hallucheck.permissions import PermissionManager,is_cloud_only_file
from integrations.hallucheck.pipeline import run_check
from integrations.hallucheck.report import render_html
from integrations.hallucheck.resolver import FileResolver,FileResolution,_clean_file_ref

TERMINAL={'completed','failed','cancelled','recovery_required'}
DEFAULTS={'extract_model':'gpt-6-luna','search_model':'gpt-6-luna','judge_model':'gpt-6.1-terra',
          'luna_model':'gpt-6-luna','terra_model':'gpt-6.1-terra','sol_model':'gpt-6.1-sol',
          'dynamic_routing':True,'reasoning_effort':'low','max_claims':12}


class CheckCancelled(BaseException):
    pass


def clean(value):
    if isinstance(value,(str,Path)):return redact(str(value))
    if isinstance(value,dict):return {key:clean(item) for key,item in value.items()}
    if isinstance(value,(list,tuple)):return [clean(item) for item in value]
    return value


class ProjectPermissions(PermissionManager):
    def __init__(self,files,project):
        super().__init__(allow_prompt=False)
        self.files=files;self.project=project
        self.grant(project['root'],'once')
    def is_path_allowed(self,target):
        if not super().is_path_allowed(target):return False
        try:self.files.path(self.project['id'],str(target))
        except (APIError,OSError,ValueError):return False
        return True


class BoundedResolver(FileResolver):
    def __init__(self,permissions):
        super().__init__(permissions);self.versions={}
    def resolve(self,raw_ref):
        cleaned=_clean_file_ref(raw_ref)
        if cleaned.startswith(('\\\\','//')) or (os.name!='nt' and PureWindowsPath(cleaned).is_absolute()):
            return FileResolution('denied',raw_ref,note='네트워크·다른 운영체제의 절대 경로는 검사할 수 없습니다.')
        reference=Path(cleaned)
        # Reject lexical escapes before resolving a path (including UNC/device paths).
        root=Path(self.permissions.project['root']).resolve()
        candidate=Path(os.path.abspath(reference if reference.is_absolute() else root/reference))
        if not candidate.is_relative_to(root) or not self.permissions.is_path_allowed(candidate):
            return FileResolution('denied',raw_ref,note='허용된 작업 폴더 안의 일반 문서만 검사할 수 있습니다.')
        result=super().resolve(raw_ref)
        if result.status not in ('found','ambiguous'):return result
        path=result.resolved_path
        if path:
            if is_cloud_only_file(path):
                return FileResolution('cloud_only',raw_ref,note='온라인 전용 문서는 다운로드하지 않고 검사를 보류했습니다.')
            try:
                stat=path.stat();self.versions.setdefault(path,(stat.st_size,stat.st_mtime_ns))
                if stat.st_size>20_000_000:
                    return FileResolution('denied',raw_ref,note='20 MB를 넘는 문서는 검사 범위를 줄여 주세요.')
                if path.suffix.lower() in ('.docx','.hwpx'):
                    with zipfile.ZipFile(path) as archive:
                        entries=archive.infolist()
                        if len(entries)>5000 or sum(item.file_size for item in entries)>80_000_000:
                            return FileResolution('denied',raw_ref,note='압축 문서의 검사 크기 한도를 초과했습니다.')
            except PermissionError:
                return FileResolution('denied',raw_ref,note='문서 읽기 권한이 없습니다.')
        return result


class LoggedClient:
    def __init__(self,service,job,client):
        self.service=service;self.job=job;self.client=client;self.responses=self
    def create(self,**kwargs):
        self.service.check_cancel(self.job['id'])
        kwargs=clean(kwargs)
        kwargs.setdefault('store',False)
        kwargs.setdefault('max_output_tokens',min(12000,self.service.manager.server.settings.load()['max_output_tokens']))
        purpose=kwargs.get('text',{}).get('format',{}).get('name','web_search')
        self.service.progress(self.job['id'],'API 검증 중 · '+kwargs['model']+' · '+purpose)
        try:response=self.client.responses.create(**kwargs)
        except CheckCancelled:raise
        except Exception as exc:
            self.service.receipt(self.job['id'],None,kwargs['model'],purpose,{},False)
            code=getattr(exc,'status_code',None)
            raise APIError('검증 API 요청에 실패했습니다'+(' (HTTP '+str(code)+')' if type(code) is int else '')+'.',502) from None
        usage=getattr(response,'usage',None)
        if hasattr(usage,'model_dump'):usage=usage.model_dump()
        elif usage is not None and not isinstance(usage,dict):
            usage={key:getattr(usage,key,None) for key in ('input_tokens','output_tokens','total_tokens')}
        usage={key:value for key,value in (usage or {}).items()
               if key in ('input_tokens','output_tokens','total_tokens') and type(value) is int and value>=0}
        self.service.receipt(self.job['id'],getattr(response,'id',None),
                             getattr(response,'model',None) or kwargs['model'],purpose,usage,
                             all(key in usage for key in ('input_tokens','output_tokens','total_tokens')))
        self.service.check_cancel(self.job['id'])
        if getattr(response,'status','completed')!='completed':
            raise APIError('검증 모델의 응답이 미완료 상태입니다. 해당 판정은 확인되지 않았습니다.',422)
        return response
    def close(self):
        try:
            if hasattr(self.client,'close'):self.client.close()
        except Exception:pass


class GroundedBackend(OpenAIBackend):
    def extract_claims(self,text):
        claims=super().extract_claims(text)
        valid=[claim for claim in claims if claim.span and claim.span in text]
        if len(valid)!=len(claims):
            raise APIError('주장 추출 모델의 원문 표기를 답변에서 확인할 수 없습니다.',422)
        return valid
    def judge(self,claim,evidence):
        from integrations.hallucheck.models import Verdict
        if not evidence.sources:
            return Verdict('insufficient',0.0,'확인 가능한 웹 출처가 없어 판정을 보류했습니다.',None,[])
        verdict=super().judge(claim,evidence)
        if verdict.verdict in ('supported','partially_supported','refuted') and not verdict.used_sources:
            return Verdict('insufficient',0.0,'판정에 사용한 실제 출처를 확인하지 못했습니다.',None,[])
        return verdict


class Verification:
    def __init__(self,router):
        self.router=router;self.manager=router.manager;self.store=router.store
        self.directory=self.store.directory/'verification';self.directory.mkdir(exist_ok=True)
        self.config_path=self.directory/'settings.json'
        self.lock=threading.RLock();self.signals={};self.clients={};self.stopping=threading.Event()
        self.queue=queue.Queue();self.sdk_factory=self.make_client
        with self.store.connect() as db:
            db.executescript("""CREATE TABLE IF NOT EXISTS verification_jobs(
                id TEXT PRIMARY KEY,chat_id TEXT,message_id TEXT,project_id TEXT,mode TEXT,status TEXT,
                source_hash TEXT,text TEXT,config TEXT,progress TEXT,result TEXT,error TEXT,
                created_at TEXT,updated_at TEXT);
                CREATE TABLE IF NOT EXISTS verification_receipts(
                id TEXT PRIMARY KEY,job_id TEXT,model TEXT,purpose TEXT,usage TEXT,known INTEGER,created_at TEXT);
                CREATE TABLE IF NOT EXISTS verification_failures(
                job_id TEXT PRIMARY KEY,phase TEXT,exception_type TEXT,frames TEXT,created_at TEXT);""")
            db.execute("UPDATE verification_jobs SET status='recovery_required',progress='서버 재시작 후 다시 검사가 필요합니다.',updated_at=? WHERE status IN ('queued','running')",(now(),))
        self.threads=[]
        for index in range(2):
            thread=threading.Thread(target=self.worker,daemon=True,name='hallucheck-'+str(index))
            thread.start();self.threads.append(thread)
    def settings(self):
        if not self.config_path.exists():return dict(DEFAULTS)
        return {**DEFAULTS,**json.loads(self.config_path.read_text(encoding='utf-8'))}
    def configure(self,body):
        result=self.settings()
        for key in DEFAULTS:
            if key not in body:continue
            value=body[key]
            if key.endswith('_model'):
                try:value=validate_model(value)
                except ValueError:raise APIError('검증 모델 ID를 확인하세요.') from None
            elif key=='dynamic_routing':
                if type(value) is not bool:raise APIError('라우팅 설정을 확인하세요.')
            elif key=='max_claims':
                if type(value) is not int or not 1<=value<=12:raise APIError('주장 개수는 1~12개입니다.')
            elif key=='reasoning_effort':
                if value not in ('none','low','medium','high'):raise APIError('검증 추론 수준을 확인하세요.')
            result[key]=value
        with self.lock:
            temporary=self.config_path.with_suffix('.tmp')
            temporary.write_text(json.dumps(result,ensure_ascii=False,indent=2)+'\n',encoding='utf-8')
            temporary.replace(self.config_path)
        return result
    def source(self,body):
        chat_id=body.get('chat_id');message_id=body.get('message_id')
        if chat_id or message_id:
            chat,message,_=self.manager.server.vault.message(chat_id,message_id)
            if message['role']!='assistant':raise APIError('검증할 답변을 찾을 수 없습니다.',404)
            if message['status']=='pending':raise APIError('응답이 끝난 뒤 검증할 수 있습니다.',409)
            text=message['content']
            with self.store.connect() as db:
                row=db.execute('SELECT project_id FROM runs WHERE chat_id=? AND answer_id=? ORDER BY created_at DESC LIMIT 1',(chat_id,message_id)).fetchone()
                if row is None:row=db.execute('SELECT project_id FROM chat_projects WHERE chat_id=?',(chat_id,)).fetchone()
            project_id=row['project_id'] if row else None
        else:
            text=body.get('text');project_id=body.get('project_id')
        if not isinstance(text,str) or not text.strip() or len(text)>2_000_000:
            raise APIError('답변 원문은 1~2000000자입니다.')
        if project_id:self.router.projects.get(project_id)
        return chat_id,message_id,project_id,text
    def start(self,body,inline=False):
        mode=body.get('mode','local')
        if mode not in ('local','local_ai','web'):raise APIError('검증 모드를 확인하세요.')
        if inline and mode!='local':raise APIError('자동 도구 검증은 로컬 검사만 지원합니다.')
        if mode!='local' and body.get('allow_api') is not True:raise APIError('API 검증 실행을 선택하세요.',403)
        chat_id,message_id,project_id,text=self.source(body)
        if len(text)>120000:raise APIError('한 번에 검사할 수 있는 범위는 120000자입니다. 근거 기록은 그대로 열 수 있습니다.')
        if mode!='web' and not project_id:raise APIError('인용 파일이 있는 프로젝트를 선택하세요.')
        if mode=='web' and project_id and not self.router.projects.get(project_id)['config']['internet']:
            raise APIError('이 프로젝트의 인터넷 연결이 꺼져 있습니다.',403)
        claude=getattr(self.manager.server,'claude',None)
        if mode!='local' and claude and claude.available() and not self.manager.server.store.path.exists():
            raise APIError('AI·웹 검증에는 OpenAI API 키가 필요합니다. 로컬 인용 검사를 사용할 수 있습니다.',401)
        if mode!='local' and not importlib.util.find_spec('openai'):
            raise APIError('AI 검증에는 requirements-verification.txt의 구성 요소가 필요합니다.',422)
        if mode!='web' and len(parse_citations_regex(text,include_uncited=True))>100:
            raise APIError('한 번에 100개 이하의 인용·사실 문장을 검사하세요.')
        source_hash=hashlib.sha256(text.encode()).hexdigest()
        configuration=encode(self.settings())
        with self.lock,self.store.connect() as db:
            duplicate=db.execute("""SELECT id FROM verification_jobs WHERE status IN ('queued','running')
                AND source_hash=? AND mode=? AND config=? AND chat_id IS ? AND message_id IS ? AND project_id IS ?
                LIMIT 1""",(source_hash,mode,configuration,chat_id,message_id,project_id)).fetchone()
            if duplicate:return self.get(duplicate['id'])
            if db.execute("SELECT count(*) FROM verification_jobs WHERE status IN ('queued','running')").fetchone()[0]>=4:
                raise APIError('진행 중인 검증이 많습니다. 완료 후 다시 실행하세요.',409)
            job_id=str(uuid4());stamp=now()
            db.execute('INSERT INTO verification_jobs VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)',
                (job_id,chat_id,message_id,project_id,mode,'queued',source_hash,
                 redact(text),configuration,'검증 대기 중',None,'',stamp,stamp))
            self.signals[job_id]=threading.Event()
        if inline:self.execute(job_id)
        else:self.queue.put(job_id)
        return self.get(job_id)
    def raw(self,job_id):
        with self.store.connect() as db:row=db.execute('SELECT * FROM verification_jobs WHERE id=?',(job_id,)).fetchone()
        if not row:raise APIError('검증 기록을 찾을 수 없습니다.',404)
        return dict(row)
    def get(self,job_id):
        row=self.raw(job_id);config=json.loads(row['config'])
        result={key:row[key] for key in ('id','chat_id','message_id','project_id','mode','status','progress','error','created_at','updated_at')}
        result['config']=config;result['text']=row['text']
        result['project']=None
        if row['project_id']:
            try:
                project=self.router.projects.get(row['project_id'])
                result['project']={key:project[key] for key in ('id','name','root')}
            except APIError:pass
        result['result']=json.loads(row['result']) if row['result'] else None
        with self.store.connect() as db:
            receipts=db.execute('SELECT model,purpose,usage,known FROM verification_receipts WHERE job_id=? ORDER BY created_at',(job_id,)).fetchall()
        result['requests']=[dict(model=r['model'],purpose=r['purpose'],usage=json.loads(r['usage']),known=bool(r['known'])) for r in receipts]
        with self.store.connect() as db:failure=db.execute('SELECT phase,exception_type,frames FROM verification_failures WHERE job_id=?',(job_id,)).fetchone()
        result['diagnostic']=dict(failure,frames=json.loads(failure['frames'])) if failure else None
        result['usage']={key:sum(r['usage'].get(key,0) for r in result['requests']) for key in ('input_tokens','output_tokens','total_tokens')}
        result['unknown_requests']=sum(not r['known'] for r in result['requests'])
        result['source_current']=True
        if row['chat_id'] and row['message_id']:
            try:
                _,message,_=self.manager.server.vault.message(row['chat_id'],row['message_id'])
                result['source_current']=hashlib.sha256(message['content'].encode()).hexdigest()==row['source_hash']
            except Exception:result['source_current']=False
        if result['result'] and row['project_id']:
            for item in result['result'].get('file_versions',[]):
                try:
                    path=self.router.files.path(row['project_id'],item['path']);stat=path.stat()
                    if [stat.st_size,stat.st_mtime_ns]!=item['version']:result['source_current']=False
                except (APIError,OSError):result['source_current']=False
        result['report_url']='/api/verification/'+row['id']+'/report' if row['result'] else None
        return result
    def list(self,chat_id=None):
        with self.store.connect() as db:
            rows=db.execute('SELECT id FROM verification_jobs'+(' WHERE chat_id=?' if chat_id else '')+
                            ' ORDER BY created_at DESC LIMIT 20', (chat_id,) if chat_id else ()).fetchall()
        keys=('id','chat_id','message_id','project_id','mode','status','progress','created_at','updated_at','source_current')
        return [{key:value[key] for key in keys} for value in (self.get(row['id']) for row in rows)]
    def active(self):
        with self.store.connect() as db:return db.execute("SELECT count(*) FROM verification_jobs WHERE status IN ('queued','running')").fetchone()[0]
    def check_cancel(self,job_id):
        with self.lock:signal=self.signals.get(job_id)
        if self.stopping.is_set() or signal and signal.is_set():raise CheckCancelled()
    def progress(self,job_id,text):
        self.check_cancel(job_id)
        with self.store.connect() as db:db.execute('UPDATE verification_jobs SET progress=?,updated_at=? WHERE id=?',(redact(text)[:500],now(),job_id))
    def receipt(self,job_id,response_id,model,purpose,usage,known):
        key=response_id or 'unknown-'+str(uuid4())
        with self.store.connect() as db:
            inserted=db.execute('INSERT OR IGNORE INTO verification_receipts VALUES(?,?,?,?,?,?,?)',
                (key,job_id,model,purpose,encode(usage),int(known),now())).rowcount
        if inserted and response_id:
            payload={'id':'verification:'+key,'model':model,'usage':usage,'purpose':'verification'}
            self.store.put_outbox(payload['id'],'usage',payload);self.manager._flush_outbox()
    def make_client(self,job):
        # The SDK chooses its compatible HTTP implementation (httpx in v2, httpx2
        # in v3). Importing a transport independently can break a valid SDK install.
        try:
            from openai import OpenAI,DefaultHttpxClient
        except ImportError:
            raise APIError('AI 검증 SDK 구성 요소를 불러오지 못했습니다. requirements-verification.txt의 설치 상태를 확인하세요.',422) from None
        http_client=DefaultHttpxClient(trust_env=False,follow_redirects=False,timeout=120)
        try:
            return OpenAI(api_key=self.manager.server.store.load(),base_url='https://api.openai.com/v1',
                          max_retries=0,timeout=120,http_client=http_client)
        except BaseException:
            http_client.close()
            raise
    def worker(self):
        while not self.stopping.is_set():
            try:job_id=self.queue.get(timeout=.5)
            except queue.Empty:continue
            try:self.execute(job_id)
            finally:self.queue.task_done()
    def execute(self,job_id):
        job=self.raw(job_id);client=None;phase='initialization'
        if job['status'] in TERMINAL:return
        try:
            self.check_cancel(job_id)
            with self.store.connect() as db:db.execute("UPDATE verification_jobs SET status='running',updated_at=? WHERE id=?",(now(),job_id))
            cfg=json.loads(job['config'])
            settings=Settings(cfg['extract_model'],cfg['search_model'],cfg['judge_model'],'openai','',cfg['reasoning_effort'],
                cfg['max_claims'],1,'',self.directory, luna_model=cfg['luna_model'],terra_model=cfg['terra_model'],
                sol_model=cfg['sol_model'],dynamic_routing=cfg['dynamic_routing'])
            if job['mode']!='local':
                phase='client_initialization'
                client=LoggedClient(self,job,self.sdk_factory(job))
                with self.lock:self.clients[job_id]=client
            progress=lambda text:self.progress(job_id,text)
            if job['mode']=='web':
                phase='web_verification'
                report=run_check(job['text'],settings,backend=GroundedBackend(settings,client=client),progress=progress)
                payload=clean(asdict(report));payload['counts']=report.counts()
                html=redact(render_html(report))
            else:
                phase='local_verification'
                project=self.router.projects.get(job['project_id'])
                permissions=ProjectPermissions(self.router.files,project)
                judge=LocalLLMJudge(settings,client=client) if client else None
                resolver=BoundedResolver(permissions)
                report=run_local_check(job['text'],settings,permissions,use_llm=bool(client),progress=progress,
                    llm_judge=judge,resolver=resolver)
                payload=clean(asdict(report));payload['counts']=report.counts()
                root=Path(project['root']).resolve()
                payload['file_versions']=[{'path':p.relative_to(root).as_posix(),'version':list(version)}
                                          for p,version in resolver.versions.items() if p.is_relative_to(root)]
                html=redact(render_local_html(report))
            self.check_cancel(job_id)
            phase='report_writing'
            payload['permission']={'automatic':True,'scope':'read_selected_project','root':project['root']} if job['mode']!='web' else None
            if job['chat_id'] and job['message_id'] and hasattr(self.router,'evidence'):
                payload['provenance']=self.router.evidence.audit(job['chat_id'],job['message_id'])
            folder=self.directory/job_id;folder.mkdir(exist_ok=True)
            (folder/'report.html').write_text(html,encoding='utf-8')
            (folder/'report.json').write_text(json.dumps(payload,ensure_ascii=False,indent=2)+'\n',encoding='utf-8')
            with self.store.connect() as db:
                db.execute("UPDATE verification_jobs SET status='completed',progress='검증 완료',result=?,updated_at=? WHERE id=?",
                           (encode(payload),now(),job_id))
        except CheckCancelled:
            with self.store.connect() as db:db.execute("UPDATE verification_jobs SET status='cancelled',progress='검증 중단',updated_at=? WHERE id=?",(now(),job_id))
        except Exception as exc:
            note=getattr(exc,'message',None)
            if not note:
                note={'client_initialization':'AI 검증 클라이언트를 초기화하지 못했습니다. SDK 구성 요소와 진단 기록을 확인하세요. API 요청은 전송하지 않았습니다.',
                      'web_verification':'웹 검증 응답 처리 중 오류가 발생했습니다. 진단 기록과 API 사용량을 확인하세요.',
                      'report_writing':'검증 보고서를 저장하는 중 오류가 발생했습니다. 원본 파일은 변경하지 않았습니다.'}.get(
                          phase,'로컬 문서 검사 중 오류가 발생했습니다. 진단 기록을 확인하세요. 원본 파일은 변경하지 않았습니다.')
            # Preserve code locations, never exception bodies, locals, prompts or keys.
            frames=[{'file':Path(frame.filename).name,'line':frame.lineno,'function':frame.name}
                    for frame in traceback.extract_tb(exc.__traceback__)[-12:]]
            with self.store.connect() as db:
                db.execute('INSERT OR REPLACE INTO verification_failures VALUES(?,?,?,?,?)',
                           (job_id,phase,type(exc).__name__,encode(frames),now()))
                db.execute("UPDATE verification_jobs SET status='failed',error=?,progress='검증 실패',updated_at=? WHERE id=?",
                           (redact(note)[:1000],now(),job_id))
        finally:
            if client:client.close()
            with self.lock:self.clients.pop(job_id,None);self.signals.pop(job_id,None)
    def cancel(self,job_id):
        self.raw(job_id)
        with self.lock:
            signal=self.signals.get(job_id)
            if signal:signal.set()
            client=self.clients.get(job_id)
        if client:
            threading.Thread(target=client.close,daemon=True).start()
        with self.store.connect() as db:
            db.execute("UPDATE verification_jobs SET status='cancelled',progress='검증 중단',updated_at=? WHERE id=? AND status='queued'",(now(),job_id))
        return self.get(job_id)
    def close(self):
        self.stopping.set()
        with self.lock:
            for signal in self.signals.values():signal.set()
            clients=list(self.clients.values())
        for client in clients:
            threading.Thread(target=client.close,daemon=True).start()
        for thread in self.threads:thread.join(timeout=2)
