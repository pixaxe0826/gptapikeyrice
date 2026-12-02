"""Thread-owned, isolated Playwright browser sessions (never a personal profile)."""
from concurrent.futures import Future
from pathlib import Path
import queue
import threading
import time
from uuid import uuid4
from urllib.parse import urlsplit

from provider import APIError
from .preview import packages
from .web import EgressProxy,destination
from .files import redact


class Browser:
    def __init__(self,store,previews,projects):
        self.store=store;self.previews=previews;self.projects=projects;self.queue=queue.Queue();self.sessions={}
        self.artifacts=store.directory/'artifacts';self.artifacts.mkdir(exist_ok=True)
        self.proxy=None;self.thread=threading.Thread(target=self.loop,daemon=True,name='project-browser');self.thread.start()
        with store.connect() as db:db.execute('CREATE TABLE IF NOT EXISTS artifacts(id TEXT PRIMARY KEY,project_id TEXT,path TEXT,mime TEXT)')
    def call(self,name,args,project,session_id=None):
        future=Future();self.queue.put((future,name,args,project,project+':'+str(session_id or 'manual')))
        try:return future.result(timeout=100)
        except TimeoutError:raise APIError('브라우저 대기 시간이 끝났습니다.') from None
    def loop(self):
        playwright=None
        while True:
            future,name,args,project,scope=self.queue.get()
            if name=='close':
                for session in self.sessions.values():session['browser'].close()
                if playwright:playwright.stop()
                if self.proxy:self.proxy.close()
                future.set_result(True);return
            try:
                if not playwright:
                    packages()
                    try:from playwright.sync_api import sync_playwright
                    except ImportError:raise APIError('브라우저 구성 요소가 없습니다. install-browser.bat을 실행하세요.') from None
                    playwright=sync_playwright().start();self.proxy=EgressProxy(self.previews.allowed,lambda project:self.projects.get(project)['config']['internet'])
                if scope not in self.sessions:
                    if len(self.sessions)>=3:
                        oldest=min(self.sessions,key=lambda k:self.sessions[k]['used']);self.sessions.pop(oldest)['browser'].close()
                    executable=next((str(p) for p in (Path('C:/Program Files/Google/Chrome/Application/chrome.exe'),Path('C:/Program Files (x86)/Microsoft/Edge/Application/msedge.exe')) if p.is_file()),None)
                    options={'headless':True,'proxy':self.proxy.credentials_for(project),'args':['--proxy-bypass-list=<-loopback>','--disable-extensions']}
                    if executable:options['executable_path']=executable
                    browser=playwright.chromium.launch(**options)
                    context=browser.new_context(service_workers='block',accept_downloads=False,viewport={'width':1280,'height':900})
                    page=context.new_page();errors=[];console=[];network=[]
                    def bounded(items,value):items.append(value);del items[:-200]
                    page.on('pageerror',lambda error,e=errors:bounded(e,redact(str(error)[:2000])))
                    page.on('console',lambda message,c=console:bounded(c,{'type':message.type,'text':redact(message.text[:1000])}))
                    page.on('requestfailed',lambda request,n=network:bounded(n,{'url':redact(request.url),'failure':request.failure}))
                    page.on('response',lambda response,n=network:bounded(n,{'url':redact(response.url),'status':response.status}) if response.status>=400 else None)
                    context.route('**/*',lambda route,request,p=project:route.continue_() if self.projects.get(p)['config']['internet'] or self.is_own(p,route.request.url) else route.abort())
                    self.sessions[scope]={'browser':browser,'context':context,'page':page,'errors':errors,'console':console,'network':network,'used':time.monotonic()}
                session=self.sessions[scope];session['used']=time.monotonic();page=session['page'];page.set_default_timeout(15000)
                if name=='browser_open':
                    url=args['url'];destination(url,lambda s,h,p:self.previews.allowed(project,s,h,p))
                    if not self.projects.get(project)['config']['internet'] and not self.is_own(project,url):raise APIError('이 프로젝트의 인터넷 연결이 꺼져 있습니다.',403)
                    session['errors'].clear();session['console'].clear();session['network'].clear();response=page.goto(url,wait_until='domcontentloaded',timeout=40000);session['http_status']=response.status if response else None
                elif name in ('browser_click','browser_fill','browser_evaluate'):
                    if not self.is_own(project,page.url):raise APIError('조작과 스크립트 실행은 이 프로젝트의 미리보기에서 사용할 수 있습니다.',403)
                    if name=='browser_click':page.locator(args['selector']).click()
                    elif name=='browser_fill':page.locator(args['selector']).fill(args['value'])
                    else:
                        result=page.evaluate(args['script'])
                        future.set_result({'url':page.url,'result':str(result)[:20000],'page_errors':session['errors'][-30:]});continue
                elif name=='browser_screenshot':
                    artifact_id=str(uuid4());target=self.artifacts/(artifact_id+'.png');page.screenshot(path=str(target),full_page=False)
                    with self.store.connect() as db:db.execute('INSERT INTO artifacts VALUES(?,?,?,?)',(artifact_id,project,str(target),'image/png'))
                    future.set_result({'artifact_id':artifact_id,'url':'/api/artifacts/'+artifact_id,'page_url':page.url,'page_errors':session['errors'][-30:],'network_errors':session['network'][-30:]});continue
                elif name!='browser_snapshot':raise APIError('브라우저 작업을 확인하세요.')
                result={'url':page.url,'http_status':session.get('http_status'),'title':page.title(),'text':page.locator('body').inner_text(timeout=10000)[:24000],
                        'elements':page.locator('button,a,input,select,textarea').evaluate_all('(els)=>els.slice(0,80).map(e=>({tag:e.tagName,id:e.id,text:e.innerText||e.getAttribute("aria-label")||e.placeholder,type:e.type}))'),
                        'page_errors':session['errors'][-30:],'console':session['console'][-30:],'network_errors':session['network'][-30:]}
                future.set_result(result);continue
            except APIError as exc:future.set_exception(exc);continue
            except Exception as exc:
                future.set_exception(APIError('브라우저 작업 실패: '+str(exc).split('\n')[0][:400]));continue
    def is_own(self,project,url):
        parsed=urlsplit(url)
        return self.previews.allowed(project,parsed.scheme,parsed.hostname,parsed.port or (443 if parsed.scheme=='https' else 80))
    def artifact(self,artifact_id):
        with self.store.connect() as db:row=db.execute('SELECT * FROM artifacts WHERE id=?',(artifact_id,)).fetchone()
        if not row:raise APIError('이미지가 없습니다.',404)
        return dict(row)
    def close(self):
        if not self.thread.is_alive():return
        future=Future();self.queue.put((future,'close',{},None,None))
        try:future.result(timeout=20)
        except TimeoutError:pass
