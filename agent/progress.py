"""Observed progress reports. No extra model calls and no inferred completion."""
import json
import threading
import time

from .files import redact
from .store import TERMINAL


TOOLS={
    'read_file':('파일 읽는 중','파일 읽기 완료'),
    'write_file':('파일 저장 중','파일 저장 완료'),
    'apply_patch':('파일 수정 중','파일 수정 완료'),
    'list_files':('파일 확인 중','파일 확인 완료'),
    'search_files':('파일 검색 중','파일 검색 완료'),
    'linked_folder_list':('연결 폴더 목록 확인 중','연결 폴더 목록 확인 완료'),
    'linked_folder_glob':('연결 폴더 파일 찾는 중','연결 폴더 파일 찾기 완료'),
    'linked_folder_search':('연결 폴더 검색 중','연결 폴더 검색 완료'),
    'linked_folder_read':('연결 폴더 파일 읽는 중','연결 폴더 파일 읽기 완료'),
    'run_command':('명령 실행 중','명령 완료'),
    'poll_command':('실행 결과 확인 중','실행 결과 확인 완료'),
    'web_search':('웹 검색 중','웹 검색 완료'),
    'fetch_url':('웹페이지 읽는 중','웹페이지 읽기 완료'),
    'browser_open':('브라우저 여는 중','브라우저 열기 완료'),
    'browser_snapshot':('화면 확인 중','화면 확인 완료'),
    'browser_screenshot':('화면 캡처 중','화면 캡처 완료'),
    'memory_upsert':('기억 저장 중','기억 저장 완료'),
    'verify_local_citations':('로컬 인용 검증 중','로컬 인용 검증 완료'),
    'read_document':('문서 원문 읽는 중','문서 원문 확인'),
    'list_evidence':('근거 목록 확인 중','근거 목록 확인'),
    'get_evidence':('원문 발췌 확인 중','원문 발췌 확인'),
    'finish_answer':('답변 근거 대조 중','답변 근거 연결'),
    'finish_with_decisions':('결정 변경과 원문 대조 중','결정 변경 근거 연결'),
    'ask_user_question':('사용자 답변 대기 중','사용자 답변 수신 완료'),
    'create_artifact':('아티팩트 생성 중','아티팩트 생성 완료'),
    'update_artifact':('아티팩트 업데이트 중','아티팩트 업데이트 완료'),
    'lsp_diagnostics':('LSP 진단 확인 중','LSP 진단 완료'),
    'lsp_definition':('심볼 정의 탐색 중','심볼 정의 확인 완료'),
    'lsp_references':('심볼 참조 검색 중','심볼 참조 확인 완료'),
    'lsp_hover':('심볼 시그니처 조회 중','심볼 정보 확인 완료'),
    'lsp_symbols':('심볼 목록 조회 중','심볼 목록 확인 완료'),
}


def activity(name,args,status=None,result=None):
    labels=TOOLS.get(name,('작업 실행 중','작업 실행 완료'))
    text=labels[0 if status is None else 1]
    phase='tool'
    if status=='failed':
        text='오류 확인 필요';phase='error'
    elif isinstance(result,dict) and result.get('status') in ('running','starting'):
        text='명령 실행 중';phase='command'
    if name in ('read_file','write_file','apply_patch','linked_folder_read'):
        path=args.get('path')
        if isinstance(path,str):text+=' · '+redact(path)[:120]
    if status is not None and isinstance(result,dict) and type(result.get('exit_code')) is int:
        text+=' · 종료 코드 '+str(result['exit_code'])
    return phase,text


class Progress:
    def __init__(self,store,interval=30,clock=time.monotonic):
        self.store=store;self.interval=interval;self.clock=clock
        self.lock=threading.RLock();self.active={}

    def report(self,run_id,phase,text):
        with self.lock:
            now=self.clock()
            self.active[run_id]={'phase':phase,'text':redact(text)[:500],
                                 'changed':now,'reported':now}
            self.store.event(run_id,'progress.report',{
                'phase':phase,'text':redact(text)[:500],'kind':'activity'})

    def forget(self,run_id):
        with self.lock:self.active.pop(run_id,None)

    def tick(self):
        with self.lock:
            now=self.clock()
            for run_id,state in list(self.active.items()):
                if now-state['reported']<self.interval:continue
                status=self.store.get(run_id)['status']
                if status in TERMINAL:
                    self.active.pop(run_id,None);continue
                state['reported']=now
                self.store.event(run_id,'progress.report',{
                    'phase':'approval' if status=='waiting_approval' else 'question' if status=='waiting_question' else state['phase'],
                    'text':'승인 대기 중' if status=='waiting_approval' else '사용자 답변 대기 중' if status=='waiting_question' else state['text'],'kind':'waiting',
                    'elapsed_seconds':int(now-state['changed'])})


def public_reports(db,run_id,limit=40):
    rows=db.execute("""SELECT seq,type,payload,created_at FROM events
                       WHERE run_id=? AND type IN ('progress.report','assistant.commentary')
                       ORDER BY seq DESC LIMIT ?""",(run_id,limit)).fetchall()
    reports=[]
    for row in reversed(rows):
        data=json.loads(row['payload'])
        text=data.get('text')
        if not isinstance(text,str) or not text.strip():continue
        reports.append({'seq':row['seq'],'created_at':row['created_at'],
                        'kind':'message' if row['type']=='assistant.commentary' else data.get('kind','activity'),
                        'phase':data.get('phase','message'),'text':redact(text)[:2000],
                        'elapsed_seconds':data.get('elapsed_seconds',0)})
    return reports
