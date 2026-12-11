"""Observed sources and answer grounds. Citation matching is not a truth verdict."""
import hashlib
from html import escape
import json
from pathlib import Path
import re
from urllib.parse import parse_qsl,quote,urlencode,urlsplit,urlunsplit
from provider import APIError
from .files import redact
from .store import encode,now


def clean(value):
    if isinstance(value,(str,Path)):return redact(str(value))
    if isinstance(value,dict):return {k:clean(v) for k,v in value.items()}
    if isinstance(value,(list,tuple)):return [clean(v) for v in value]
    return value


def safe_url(value):
    try:
        p=urlsplit(value)
        if p.scheme not in ('http','https') or not p.hostname or p.username or p.password:return ''
        params=[(k,'[REDACTED]' if re.search('token|secret|password|session|api.?key|auth',k,re.I) else v)
                for k,v in parse_qsl(p.query,keep_blank_values=True)]
        return redact(urlunsplit((p.scheme,p.netloc,p.path,urlencode(params),p.fragment)))
    except (ValueError,TypeError):return ''


def escaped(value):
    return re.sub(r'([\\\[\]\x60*])',r'\\\1',escape(str(value),quote=False))


def evidence_level(config):
    if config.get('evidence_level') == 'strict' or (
            'evidence_level' not in config and config.get('evidence_required') is True):
        return 'strict'
    prompt = config.get('prompt', '')
    asks_for_sources = re.search(
        r'출처|인용|근거(?:를|와|도|까지)?\s*(?:제시|첨부|포함|달|찾|알려|보여)|사실\s*(?:확인|검증)|팩트\s*체크|'
        r'검증(?:해|하|을|할)|조사(?:해|하고|하여|해서)|검색(?:해|해서)\s*(?:알려|정리)|'
        r'\b(?:research|citations?|fact[- ]check|find sources|cite|look up|verify (?:this|these|the) (?:claims?|facts?|sources?|report|statement))\b|'
        r'\b(?:with|include|provide|show|find) (?:reliable |primary )?sources\b', prompt, re.I)
    return 'strict' if asks_for_sources else 'auto'


class Evidence:
    def __init__(self,router):
        self.router=router;self.store=router.store
        with self.store.connect() as db:
            db.executescript("""CREATE TABLE IF NOT EXISTS evidence_sources(
                id TEXT PRIMARY KEY,run_id TEXT,call_id TEXT,project_id TEXT,kind TEXT,title TEXT,
                metadata TEXT,snapshot TEXT,snapshot_hash TEXT,created_at TEXT);
                CREATE INDEX IF NOT EXISTS evidence_run ON evidence_sources(run_id,created_at);
                CREATE TABLE IF NOT EXISTS evidence_answers(
                run_id TEXT PRIMARY KEY,answer TEXT,sections TEXT,created_at TEXT,
                level TEXT NOT NULL DEFAULT 'strict');""")
            db.execute('BEGIN IMMEDIATE')
            if 'level' not in {row[1] for row in db.execute('PRAGMA table_info(evidence_answers)')}:
                db.execute("ALTER TABLE evidence_answers ADD COLUMN level TEXT NOT NULL DEFAULT 'strict'")

    def save(self,run,call_id,index,kind,title,metadata,snapshot,*,keep_full=False):
        sid='ev_'+hashlib.sha256((run['id']+'\0'+call_id+'\0'+str(index)).encode()).hexdigest()[:24]
        snapshot=redact(str(snapshot))
        if not keep_full:snapshot=snapshot[:64000]
        metadata=clean(metadata)
        with self.store.connect() as db:
            db.execute('INSERT OR IGNORE INTO evidence_sources VALUES(?,?,?,?,?,?,?,?,?,?)',
                (sid,run['id'],call_id,run['project_id'],kind,redact(title)[:500],
                 encode(metadata),snapshot,hashlib.sha256(snapshot.encode()).hexdigest(),now()))
        return {'id':sid,'kind':kind,'title':redact(title)[:500],
                'locator':metadata.get('locator',''),'url':'/api/evidence/'+sid}

    def capture(self,name,args,result,run,call_id,status):
        if name in ('finish_answer','finish_with_decisions','list_evidence','get_evidence'):return result
        refs=[];data=result if isinstance(result,dict) else {'result':result}
        meta={'tool':name,'tool_status':status,'status':data.get('status'),
              'observed_at':now(),'truncated':bool(data.get('truncated',False))}
        if isinstance(args.get('path'),str):meta['requested_path']=redact(args['path'])
        if isinstance(args.get('locator'),str):meta['requested_locator']=args['locator']
        if args.get('url'):meta['requested_url']=safe_url(args['url'])
        kind='operation';title=name;snapshot=encode(clean(data))
        if name.startswith('github_'):
            meta['url']=safe_url(data.get('url',''))
            title=meta['url'] or name
        if status=='succeeded' and name in ('read_file','read_document'):
            path=self.router.files.path(run['project_id'],data['path'])
            meta.update(path=data['path'],content_hash=data.get('content_hash'),
                offset=data.get('offset'),end_line=data.get('end_line'),page=data.get('page'),
                document_type=data.get('document_type','text'),page_spans=data.get('page_spans',[]),
                locator=data.get('locator') or str(data.get('offset',1))+'~'+str(data.get('end_line',1))+'행')
            kind='local_document';title=data['path'];snapshot=data.get('content',data.get('text',''))
            with self.store.connect() as db:
                generated=db.execute('SELECT f.id FROM file_changes f JOIN runs r ON r.id=f.run_id WHERE f.project_id=? AND f.path=? AND f.after_hash=? LIMIT 1',
                    (run['project_id'],data['path'],data.get('content_hash'))).fetchone()
            meta['origin']='editor_buffer' if data.get('editor_buffer') else 'agent_generated' if generated else 'project_document'
            try:s=path.stat();meta['version']=[s.st_size,s.st_mtime_ns]
            except OSError:pass
        elif status=='succeeded' and name in ('fetch_url','browser_open','browser_snapshot') and data.get('text') is not None:
            kind='web_page';meta.update(url=safe_url(data.get('url','')),http_status=data.get('http_status'),
                fetched_at=data.get('fetched_at') or now(),observation='retrieved_page')
            title=data.get('title') or meta['url'] or name;snapshot=data['text']
            if meta['http_status'] and meta['http_status']>=400:kind='web_error'
        elif status=='succeeded' and name=='web_search':
            kind='web_search';title='웹 검색 · 출처 미수신';snapshot=data.get('text','')
            meta.update(observation='search_summary_not_page',locator='검색 결과 요약')
            for index,source in enumerate(data.get('sources',[])):
                url=safe_url(source.get('url',''))
                if url:refs.append(self.save(run,call_id,index,'web_search',source.get('title') or url,
                    dict(meta,url=url,observation='search_summary_not_page',locator='검색 결과 요약'),data.get('text','')))
        elif status=='succeeded' and name in ('search_chats','read_chat'):
            entries=data.get('sources',[]) if name=='search_chats' else [dict(m,chat_id=data['chat_id'],message_id=m['id'],title=data.get('title',''),excerpt=m['content']) for m in data.get('messages',[])]
            for index,entry in enumerate(entries):
                info=dict(meta,chat_id=entry['chat_id'],message_id=entry['message_id'],role=entry.get('role'),
                    source_hash=entry.get('source_hash'),backed_up=entry.get('backed_up',False),
                    retrieval=entry.get('retrieval'),semantic_score=entry.get('semantic_score'),
                    source_project_id=entry.get('project_id'),message_index=entry.get('message_index',data.get('offset',0)+index),
                    submitted_at=entry.get('submitted_at'),time_basis=entry.get('time_basis','unknown'),decision_candidate=entry.get('decision_candidate',False),
                    locator=('사용자' if entry.get('role')=='user' else '모델')+' · 메시지 '+str(entry.get('message_index',data.get('offset',0)+index)+1))
                refs.append(self.save(run,call_id,index,'chat_message',entry.get('title') or '대화 원문',info,entry['excerpt']))
        elif name in ('run_command','poll_command','shell_script','run_project_check'):
            kind='command';title='실행 결과'
            meta.update(command_id=data.get('command_id'),exit_code=data.get('exit_code'),
                        locator='종료 코드 '+str(data.get('exit_code'))+' · 표준 출력/오류',
                        log_scope='각 스트림의 마지막 최대 16000 bytes; 전체 로그는 명령 기록에 보존')
            snapshot='status='+str(data.get('status'))+'\nexit_code='+str(data.get('exit_code'))+'\ncommand_id='+str(data.get('command_id'))+'\n[stdout]\n'+redact(data.get('stdout',''))+'\n[stderr]\n'+redact(data.get('stderr',''))
            if data.get('argv'):meta['argv_preview']=redact(encode(data['argv']))[:500]
        elif name in ('write_file','apply_patch') and data.get('change_id'):
            kind='local_change';title=data['path']
            meta.update(path=data['path'],content_hash=data.get('content_hash'),change_id=data['change_id'],
                        locator='파일 변경 diff · '+data['change_id'])
            snapshot='path='+data['path']+'\ncontent_hash='+str(data.get('content_hash'))+'\n'+data.get('diff','')
        elif name=='browser_screenshot' and data.get('artifact_id'):
            kind='image';title='화면 캡처';meta.update(artifact_id=data['artifact_id'],
                url=safe_url(data.get('page_url','')),locator='화면 캡처 '+data['artifact_id'])
            artifact=Path(self.router.browser.artifact(data['artifact_id'])['path'])
            meta['artifact_sha256']=hashlib.sha256(artifact.read_bytes()).hexdigest()
        if not refs:refs.append(self.save(run,call_id,0,kind,title,meta,snapshot,keep_full=name.startswith('mcp__')))
        return dict(data,evidence=refs)

    def scope(self,run):
        if run.get('parent_run_id'):
            return 's.run_id=?',(run['id'],)
        return """(s.run_id=? OR r.parent_run_id=? OR
                   (r.parent_run_id IS NULL AND r.chat_id=? AND s.project_id=? AND r.created_at<=?))""",(
            run['id'],run['id'],run.get('chat_id'),run['project_id'],run.get('created_at',''))

    def get(self,sid,run=None):
        if not isinstance(sid,str) or not re.fullmatch('ev_[a-f0-9]{24}',sid):raise APIError('근거 ID를 확인하세요.',404)
        sql='SELECT s.* FROM evidence_sources s JOIN runs r ON r.id=s.run_id WHERE s.id=?';values=(sid,)
        if run:
            clause,params=self.scope(run);sql+=' AND '+clause;values+=params
        with self.store.connect() as db:row=db.execute(sql,values).fetchone()
        if not row:raise APIError('이 작업에서 사용할 수 있는 근거가 아닙니다.',404)
        result=dict(row);result['metadata']=json.loads(result['metadata']);return result

    def listing(self,run,offset=0,limit=30,*,current_only=False):
        if type(offset) is not int or offset<0 or type(limit) is not int or not 1<=limit<=100:raise APIError('근거 목록 범위를 확인하세요.')
        clause,params=('(s.run_id=? OR r.parent_run_id=?)',(run['id'],run['id'])) if current_only else self.scope(run)
        with self.store.connect() as db:
            total=db.execute('SELECT count(*) FROM evidence_sources s JOIN runs r ON r.id=s.run_id WHERE '+clause,params).fetchone()[0]
            rows=db.execute('SELECT s.id,s.kind,s.title,s.metadata,s.created_at FROM evidence_sources s JOIN runs r ON r.id=s.run_id WHERE '+
                clause+' ORDER BY s.created_at DESC,s.rowid DESC LIMIT ? OFFSET ?',(*params,limit,offset)).fetchall()
        return {'sources':[dict(r,metadata=json.loads(r['metadata'])) for r in rows],
                'total':total,'next_offset':offset+limit if total>offset+limit else None}

    def current(self,source,cache=None):
        meta=source['metadata']
        if source['kind']=='chat_message' and meta.get('source_hash'):
            try:
                _,message,_=self.router.manager.server.vault.message(meta['chat_id'],meta['message_id'])
                return hashlib.sha256(message['content'].encode()).hexdigest()==meta['source_hash']
            except Exception:return False
        if source['kind']!='local_document' or not meta.get('content_hash'):return None
        key=(source['project_id'],meta['path'],meta['content_hash'])
        if cache is not None and key in cache:return cache[key]
        try:
            from integrations.hallucheck.permissions import is_cloud_only_file
            path=self.router.files.path(source['project_id'],meta['path'])
            result=not is_cloud_only_file(path) and path.stat().st_size<=20_000_000 and hashlib.sha256(path.read_bytes()).hexdigest()==meta['content_hash']
        except (APIError,OSError):result=False
        if cache is not None:cache[key]=result
        return result

    def reference(self,source,text,historical=False,cache=None):
        if not isinstance(text,str) or len(text)>2000:raise APIError('인용문은 2000자 이하입니다.')
        if source['kind']!='image' and (not text.strip() or text not in source['snapshot']):
            raise APIError('선택한 인용문을 실제 조회 기록에서 찾지 못했습니다.')
        if source['kind']=='image' and text:raise APIError('이미지는 직접 인용문 대신 시각 판독 근거로 사용하세요.')
        fresh=self.current(source,cache)
        if fresh is False and not historical:raise APIError('근거 파일이 변경됐거나 현재 읽을 수 없습니다. 다시 읽거나 historical=true로 이전 버전을 명시하세요.',409)
        meta=source['metadata'];location=meta.get('locator','조회 기록');anchor=''
        quote_key=hashlib.sha256(text.encode()).hexdigest()[:16]
        if source['kind']=='local_document' and meta.get('offset') is not None and text:
            start=meta['offset']+source['snapshot'][:source['snapshot'].index(text)].count('\n')
            end=start+text.rstrip('\n').count('\n');location=str(start)+'~'+str(end)+'행'
            anchor='#L'+str(start)+'-L'+str(end)
        elif source['kind']=='local_document' and meta.get('page'):anchor='#page='+str(meta['page'])
        if text and meta.get('page_spans'):
            position=source['snapshot'].index(text)
            span=next((s for s in meta['page_spans'] if s['start']<=position<s['end']),None)
            if span:
                location=str(span['page'])+'페이지'
                if span.get('label') and span['label']!=str(span['page']):location+=' · 인쇄 쪽 '+span['label']
        label=source['title']+' · '+location+(' · 이전 버전' if historical else '')
        links='['+escaped(label.replace('\n',' '))+'](/api/evidence/'+source['id']+'#q-'+quote_key+')'
        if source['kind']=='local_document' and not historical and meta.get('document_type') not in ('pdf','docx','hwpx'):
            links+=' · [파일]('+quote(meta['path'],safe='/')+anchor+')'
        elif meta.get('url'):links+=' · [사이트]('+meta['url'].replace(')','%29').replace('(','%28')+')'
        if source['kind']=='chat_message' and meta.get('chat_id') and meta.get('message_id'):
            links+=' · [원문 발언 열기](/?chat_id='+quote(meta['chat_id'],safe='')+'&message_id='+quote(meta['message_id'],safe='')+')'
        if source['kind']=='web_search':links+=' · 검색 요약/원문 미확인'
        return {'id':source['id'],'quote':text,'locator':location,'historical':historical,
                'quote_key':quote_key,'file_current':fresh,'snapshot_hash':source['snapshot_hash'],'links':links}

    def validate_links(self,text,sources,run):
        from .filelinks import local_path
        urls={s['metadata'].get('url') for s in sources if s['metadata'].get('url')}
        paths={s['metadata'].get('path') for s in sources if s['metadata'].get('path')}
        prose=re.sub(r'(?ms)^\s*\x60{3}.*?^\s*\x60{3}\s*$','',text)
        for target in re.findall(r'\[[^\]]*\]\(([^)\s]+)\)',prose):
            if target.startswith(('http://','https://')):
                if safe_url(target) not in urls:raise APIError('답변의 웹 링크에 연결된 실제 조회 근거가 없습니다.')
            else:
                try:
                    path=local_path(target);resolved=self.router.files.path(run['project_id'],path)
                    relative=resolved.relative_to(Path(self.router.projects.get(run['project_id'])['root'])).as_posix()
                except (APIError,OSError,ValueError):raise APIError('답변의 파일 링크 범위를 확인하세요.') from None
                if relative not in paths:raise APIError('답변의 파일 링크에 연결된 조회·변경 근거가 없습니다.')

    def finish(self,run,sections,decision_changes=()):
        if not isinstance(sections,list) or not 1<=len(sections)<=1000:raise APIError('답변은 1~1000개 근거 문단으로 구성하세요.')
        rendered=[];saved=[];cache={}
        for section in sections:
            text=section.get('text');kind=section.get('kind');refs=section.get('evidence',[])
            if not isinstance(text,str) or not text.strip() or len(text)>2_000_000:raise APIError('답변 문단을 확인하세요.')
            if kind not in ('observed','inference','unverified'):raise APIError('관찰·추론·미확인을 구분하세요.')
            if not isinstance(refs,list) or len(refs)>32:raise APIError('문단별 근거는 최대 32개입니다.')
            if kind!='unverified' and not refs:raise APIError('관찰·추론 문단에는 실제 근거가 필요합니다.')
            if re.search(r'/api/evidence/|ev_[a-f0-9]{24}',text):raise APIError('근거 링크는 evidence 필드로 지정하세요.')
            checked=[];sources=[]
            for ref in refs:
                source=self.get(ref.get('id'),run)
                if kind=='observed' and source['kind'] in ('web_search','web_error'):
                    raise APIError('검색 요약·오류 페이지는 사실의 원문 근거가 아닙니다. 본문을 읽거나 추론·미확인으로 구분하세요.')
                if type(ref.get('historical')) is not bool:raise APIError('이전 버전 여부를 지정하세요.')
                checked.append(self.reference(source,ref.get('quote'),ref['historical'],cache))
                sources.append(source)
            self.validate_links(text,sources,run)
            prefix={'observed':'','inference':'**추론** · ','unverified':'**미확인** · '}[kind]
            block=prefix+redact(text)
            if checked:block+=' (근거: '+'; '.join(ref['links'] for ref in checked)+')'
            for ref in checked:
                if ref['quote']:block+='\n\n> '+escaped(ref['quote']).replace('\r','').replace('\n','\n> ')
            rendered.append(block);saved.append({'text':redact(text),'kind':kind,'evidence':checked})
        for change in decision_changes:
            checked=[]
            for key in ('previous','latest'):
                ref=change[key];checked.append(self.reference(self.get(ref['id'],run),ref['quote'],False,cache))
            updated=change['status']=='updated'
            table=lambda text:escaped(text).replace('|','\\|').replace('\r','').replace('\n','<br>')
            block='**'+table(change['topic'])+' · '+('결정 변경' if updated else '확인 필요')+'**\n\n'+table(change['change'])+'\n\n'
            block+='| 구분 | 발언 | 원문 |\n| --- | --- | --- |\n'
            for label,key,ref in zip(('이전','현재') if updated else ('발언 1','발언 2'),('previous','latest'),checked):
                source=change[key+'_source'];stamp=source.get('submitted_at') or '발언 시각 미상'
                block+='| '+label+' | '+table(change[key]['quote'])+' | '+ref['links']+'<br>'+table(stamp)+' |\n'
            if not updated:block+='\n질문·가정 또는 발언 순서가 불명확해 현재 결정을 자동으로 지정하지 않았습니다.'
            rendered.append(block)
            saved.append(dict(text=change['change'],kind='inference',evidence=checked,decision_change={k:change[k] for k in ('topic','status','previous_source','latest_source','order_basis')}))
        answer='\n\n'.join(rendered)
        if len(answer)>2_000_000:raise APIError('근거를 포함한 답변이 기존 응답 크기 제한을 초과했습니다.')
        self._save_answer(run, answer, saved, 'strict')
        return {'status':'grounded','answer':answer,'sections':len(saved),
                'note':'조회 기록과 인용문의 연결을 확인했습니다. 의미 판정은 별도 검증입니다.'}

    def _save_answer(self, run, answer, sections, level):
        with self.store.connect() as db:
            db.execute('INSERT OR REPLACE INTO evidence_answers '
                       '(run_id,answer,sections,created_at,level) VALUES(?,?,?,?,?)',
                       (run['id'], answer, encode(sections), now(), level))

    def attach(self, run, text):
        with self.store.connect() as db:
            rows = db.execute("""SELECT id, kind, title, metadata FROM evidence_sources
                WHERE run_id=? AND kind IN ('local_change','command','local_document','web_page','web_search','image')
                ORDER BY rowid DESC LIMIT 8""", (run['id'],)).fetchall()
        if rows:
            links = []
            for row in reversed(rows):
                meta = json.loads(row['metadata'])
                label = row['title'] + (' · 종료 코드 ' + str(meta['exit_code']) if meta.get('exit_code') is not None else '')
                links.append('[' + escaped(label.replace('\n', ' ')) + '](/api/evidence/' + row['id'] + ')')
            text += '\n\n작업 기록 · ' + ' · '.join(links)
        self._save_answer(run, text, [], 'auto')
        return text

    def for_answer(self,chat_id,message_id):
        _,message,_=self.router.manager.server.vault.message(chat_id,message_id)
        if message['role']!='assistant':raise APIError('근거를 확인할 답변이 없습니다.',404)
        with self.store.connect() as db:row=db.execute('SELECT id FROM runs WHERE chat_id=? AND answer_id=? ORDER BY created_at DESC LIMIT 1',(chat_id,message_id)).fetchone()
        if not row:return {'sources':[],'total':0,'next_offset':None,'claims':[],'project':None,'recorded':False}
        run=self.store.get(row['id']);project=self.router.projects.get(run['project_id'])
        with self.store.connect() as db:answer=db.execute('SELECT * FROM evidence_answers WHERE run_id=?',(run['id'],)).fetchone()
        level = answer['level'] if answer else 'none'
        result = self.listing(run, 0, 100, current_only=level == 'auto')
        result.update(claims=json.loads(answer['sections']) if answer else [],recorded=bool(answer), level=level,
            project={k:project[k] for k in ('id','name','root')},run_id=run['id'],
            permission={'automatic':True,'scope':'read_selected_project','root':project['root']})
        return result

    def audit(self,chat_id,message_id):
        data=self.for_answer(chat_id,message_id);items=[];cache={}
        for section in data['claims']:
            for ref in section['evidence']:
                try:
                    source=self.get(ref['id'])
                    matched=None if source['kind']=='image' else (source['snapshot_hash']==ref['snapshot_hash'] and
                        bool(ref['quote']) and ref['quote'] in source['snapshot'])
                    item={'id':ref['id'],'claim':section['text'],'kind':section['kind'],
                        'quote':ref['quote'],'quote_key':ref.get('quote_key'),'locator':ref['locator'],'historical':ref['historical'],
                        'quote_matches_snapshot':matched,'file_current':self.current(source,cache),
                        'source_kind':source['kind'],'source_title':source['title'],'metadata':source['metadata']}
                except APIError:item={'id':ref['id'],'claim':section['text'],'quote_matches_snapshot':False,'missing':True}
                items.append(item)
        data.update(items=items,unverified_sections=sum(s['kind']=='unverified' for s in data['claims']),
            quote_mismatches=sum(item['quote_matches_snapshot'] is False for item in items),
            stale_files=sum(item.get('file_current') is False and not item.get('historical') for item in items),
            semantic_verification='not_performed')
        # Detect edits to the answer itself rather than attributing an old report to new prose.
        if data.get('run_id'):
            with self.store.connect() as db:row=db.execute('SELECT answer FROM evidence_answers WHERE run_id=?',(data['run_id'],)).fetchone()
            chat=self.router.manager.server.vault.get(chat_id)
            actual=next(m['content'] for m in chat['messages'] if m['id']==message_id)
            data['answer_current']=bool(row and row['answer']==actual)
        else:data['answer_current']=False
        return data

    def read_document(self,project_id,path,locator):
        from .verification import ProjectPermissions,BoundedResolver
        from integrations.hallucheck.documents import load_document,resolve_locator
        from integrations.hallucheck.citations import parse_locator_text
        project=self.router.projects.get(project_id);target=self.router.files.path(project_id,path)
        if not isinstance(locator,str) or len(locator)>500:raise APIError('문서 위치는 500자 이하로 지정하세요.')
        try:
            resolution=BoundedResolver(ProjectPermissions(self.router.files,project)).resolve(str(target))
            if resolution.status!='found':raise APIError(resolution.note or '문서를 읽을 수 없습니다.',422)
            before=hashlib.sha256(target.read_bytes()).hexdigest()
            doc=load_document(target);spec=parse_locator_text(locator);found=resolve_locator(doc,spec)
            if found.status not in ('valid','no_locator'):raise APIError(found.note or '문서 위치를 확인할 수 없습니다.',422)
            if hashlib.sha256(target.read_bytes()).hexdigest()!=before:raise APIError('읽는 중 파일이 변경됐습니다. 다시 읽어 주세요.',409)
        except APIError:raise
        except PermissionError:raise APIError('문서 읽기 권한이 없습니다.',403) from None
        except ImportError:raise APIError('문서 추출 구성 요소를 확인하세요. requirements-verification.txt를 사용합니다.',422) from None
        except Exception:raise APIError('문서 형식이 손상되었거나 지원하지 않는 구조입니다.',422) from None
        text=redact(found.primary_text)
        if not text.strip():raise APIError('추출 가능한 원문 텍스트가 없습니다. 스캔/OCR 자료는 별도 판독 근거가 필요합니다.',422)
        spans=[]
        if doc.doc_type=='pdf':
            # Walk whole parser-produced page blocks; body text cannot forge a page header.
            chunks={c.page:c for c in doc.chunks};cursor=0
            if text.startswith('['):
                while cursor<min(len(text),32000):
                    marker=re.match(r'\[(\d+)페이지[^\]]*\]\n',text[cursor:])
                    chunk=chunks.get(int(marker.group(1))) if marker else None
                    if not chunk:break
                    body=redact(chunk.text);end=cursor+marker.end()+len(body)
                    if text[cursor+marker.end():end]!=body:break
                    spans.append({'start':cursor,'end':min(end,32000),'page':chunk.page,'label':chunk.page_label})
                    cursor=end+2
            else:
                for chunk in doc.chunks:
                    body=redact(chunk.text)
                    if not body.strip():continue
                    if cursor>=32000:break
                    if not text.startswith(body,cursor):break
                    spans.append({'start':cursor,'end':min(cursor+len(body),32000),'page':chunk.page,'label':chunk.page_label})
                    cursor+=len(body)+2
        return {'path':target.relative_to(Path(project['root'])).as_posix(),'text':text[:32000],
                'locator':found.resolved_label or locator or '문서 전체','content_hash':before,
                'document_type':doc.doc_type,'page':spans[0]['page'] if spans else None,'page_spans':spans,
                'truncated':len(text)>32000,'source_type':'local_document'}
