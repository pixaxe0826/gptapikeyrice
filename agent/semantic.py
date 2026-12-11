"""Rebuildable semantic history index. Originals and sharing rules remain authoritative."""
from array import array
from contextlib import contextmanager
import hashlib
import heapq
import json
import math
from pathlib import Path
import sqlite3
import threading
import time
from urllib import error, request
from uuid import uuid4

from knowledge import VaultError
from provider import APIError
from runtime_paths import tls_context
from .files import redact

MODEL='text-embedding-3-small'
DIMENSIONS=512
NAMESPACE=MODEL+':512:chunks-v1'
CHUNK=1000
STRIDE=840
MIN_SCORE=.30


class SearchCancelled(Exception):pass


def digest(text):return hashlib.sha256(text.encode('utf-8')).hexdigest()


def vector(value):
    if not isinstance(value,(list,tuple,array)) or len(value)!=DIMENSIONS or any(type(n) not in (int,float) or not math.isfinite(n) for n in value):
        raise APIError('의미 검색 벡터 형식을 확인하지 못했습니다.',502)
    norm=math.hypot(*value)
    if not norm or not math.isfinite(norm):raise APIError('의미 검색 벡터가 비어 있습니다.',502)
    return array('f',(n/norm for n in value))


class OpenAIEmbeddings:
    def __init__(self,key_store,usage):self.keys=key_store;self.usage=usage
    def available(self):return self.keys.path.exists()
    def embed(self,texts):
        class NoRedirect(request.HTTPRedirectHandler):
            def redirect_request(self,*args,**kwargs):return None
        body=dict(model=MODEL,dimensions=DIMENSIONS,input=texts,encoding_format='float')
        req=request.Request('https://api.openai.com/v1/embeddings',data=json.dumps(body,ensure_ascii=False).encode(),
            headers={'Authorization':'Bearer '+self.keys.load(),'Content-Type':'application/json','User-Agent':'GPTLocalSemantic/1.0'})
        opener=request.build_opener(request.ProxyHandler({}),NoRedirect(),request.HTTPSHandler(context=tls_context()))
        try:
            with opener.open(req,timeout=15) as response:raw=response.read(4_000_001)
            if len(raw)>4_000_000:raise ValueError('Oversized embeddings')
            data=json.loads(raw)
            if not isinstance(data,dict) or not isinstance(data.get('usage'),dict):raise ValueError('Embedding response shape')
            # Record a successful billed response before interpreting its vectors.
            usage=data.get('usage',{});tokens=usage.get('total_tokens')
            if type(tokens) is not int or tokens<0:raise ValueError('Missing usage')
            self.usage.record('embedding-'+str(uuid4()),MODEL,dict(input_tokens=tokens,output_tokens=0,total_tokens=tokens),'embeddings')
            rows=data['data']
            if not isinstance(rows,list) or len(rows)!=len(texts) or sorted(r['index'] for r in rows)!=list(range(len(texts))):raise ValueError('Embedding count')
            return [vector(row['embedding']) for row in sorted(rows,key=lambda row:row['index'])]
        except error.HTTPError as exc:
            status=exc.code;exc.close()
            raise APIError('의미 검색 API 요청에 실패했습니다. 키 권한·크레딧·연결을 확인하세요.',status if status in (401,403,429) else 502) from None
        except (OSError,TimeoutError,ValueError,KeyError,TypeError):
            raise APIError('의미 검색 서버의 응답을 확인하지 못했습니다.',502) from None


class SemanticHistory:
    def __init__(self,vault,embedder,stopping=lambda:False,blocked_chats=lambda:set()):
        self.vault=vault;self.embedder=embedder;self.stopping=stopping
        self.blocked_chats=blocked_chats
        self.path=Path(vault.root)/'history-index'/'semantic.sqlite3'
        self.lock=threading.RLock();self.chat_locks={};self.local=threading.local()
        self.cooldown=0;self.active=0;self.state=dict(status='idle',model=MODEL,dimensions=DIMENSIONS)

    @contextmanager
    def connect(self):
        if self.path.is_symlink() or self.path.parent.is_symlink() or not self.path.resolve().is_relative_to(self.vault.root.resolve()):raise OSError('Unsafe semantic index path')
        self.path.parent.mkdir(parents=True,exist_ok=True)
        db=sqlite3.connect(self.path,timeout=5);db.row_factory=sqlite3.Row
        try:
            db.executescript('''CREATE TABLE IF NOT EXISTS vectors(namespace TEXT,digest TEXT,value BLOB,PRIMARY KEY(namespace,digest));
                CREATE TABLE IF NOT EXISTS docs(namespace TEXT,chat_id TEXT,message_id TEXT,hash TEXT,PRIMARY KEY(namespace,chat_id,message_id));
                CREATE TABLE IF NOT EXISTS chunks(namespace TEXT,chat_id TEXT,message_id TEXT,offset INTEGER,length INTEGER,digest TEXT,PRIMARY KEY(namespace,chat_id,message_id,offset));
                CREATE TABLE IF NOT EXISTS segments(namespace TEXT,chat_id TEXT,id TEXT,PRIMARY KEY(namespace,chat_id,id));''')
            yield db;db.commit()
        except Exception:db.rollback();raise
        finally:db.close()

    def _vectors(self,texts,cancelled):
        texts=[redact(t) for t in texts];keys=[digest(t) for t in texts];known={}
        with self.connect() as db:
            for key in set(keys):
                row=db.execute('SELECT value FROM vectors WHERE namespace=? AND digest=?',(NAMESPACE,key)).fetchone()
                if row:
                    try:
                        values=array('f');values.frombytes(row[0]);known[key]=vector(values)
                    except (ValueError,APIError):
                        db.execute('DELETE FROM vectors WHERE namespace=? AND digest=?',(NAMESPACE,key))
        missing=list(dict.fromkeys(key for key in keys if key not in known));material=dict(zip(keys,texts))
        for start in range(0,len(missing),64):
            if cancelled() or self.stopping():raise SearchCancelled()
            batch=missing[start:start+64];values=self.embedder.embed([material[k] for k in batch])
            if len(values)!=len(batch):raise APIError('의미 검색 벡터 개수가 다릅니다.',502)
            values=[vector(v) for v in values]
            with self.connect() as db:
                for key,value in zip(batch,values):
                    db.execute('INSERT OR REPLACE INTO vectors VALUES(?,?,?)',(NAMESPACE,key,value.tobytes()));known[key]=value
        return [known[key] for key in keys]

    def _index_messages(self,chat,messages,excluded,cancelled):
        pending=[]
        with self.connect() as db:
            for _,m in messages:
                if m['id'] in excluded or m['status']!='complete' or not m['content'].strip():continue
                source_hash=digest(m['content'])
                old=db.execute('SELECT hash FROM docs WHERE namespace=? AND chat_id=? AND message_id=?',(NAMESPACE,chat['id'],m['id'])).fetchone()
                healthy=False
                if old and old[0]==source_hash:
                    counts=db.execute('''SELECT count(*),sum(CASE WHEN length(v.value)=? THEN 1 ELSE 0 END)
                        FROM chunks c LEFT JOIN vectors v USING(namespace,digest) WHERE c.namespace=? AND c.chat_id=? AND c.message_id=?''',
                        (DIMENSIONS*4,NAMESPACE,chat['id'],m['id'])).fetchone()
                    healthy=counts[0]==len(range(0,len(m['content']),STRIDE)) and counts[1]==counts[0]
                if not healthy:pending.append((m,source_hash))
        for start in range(0,len(pending),32):
            group=pending[start:start+32];chunks=[]
            for m,source_hash in group:
                for offset in range(0,len(m['content']),STRIDE):
                    text=m['content'][offset:offset+CHUNK]
                    chunks.append((m['id'],offset,len(text),text))
            self._vectors([row[3] for row in chunks],cancelled)
            with self.connect() as db:
                for m,source_hash in group:
                    db.execute('DELETE FROM chunks WHERE namespace=? AND chat_id=? AND message_id=?',(NAMESPACE,chat['id'],m['id']))
                    db.execute('INSERT OR REPLACE INTO docs VALUES(?,?,?,?)',(NAMESPACE,chat['id'],m['id'],source_hash))
                db.executemany('INSERT INTO chunks VALUES(?,?,?,?,?,?)',[(NAMESPACE,chat['id'],mid,offset,length,digest(redact(text))) for mid,offset,length,text in chunks])

    def _sync(self,chat,excluded,cancelled):
        with self.lock:lock=self.chat_locks.setdefault(chat['id'],threading.Lock())
        with lock:
            with self.connect() as db:
                missing=db.execute('''SELECT 1 FROM chunks c LEFT JOIN vectors v USING(namespace,digest)
                    WHERE c.namespace=? AND c.chat_id=? AND (v.value IS NULL OR length(v.value)!=?) LIMIT 1''',(NAMESPACE,chat['id'],DIMENSIONS*4)).fetchone()
                if missing:db.execute('DELETE FROM segments WHERE namespace=? AND chat_id=?',(NAMESPACE,chat['id']))
                done={r[0] for r in db.execute('SELECT id FROM segments WHERE namespace=? AND chat_id=?',(NAMESPACE,chat['id']))}
            ordinal=0
            for segment in chat.get('history',{}).get('segments',[]):
                if segment['id'] not in done:
                    messages=self.vault.history.read(chat,segment)
                    # Exclusions may change each query. Do not mark a partially indexed segment complete.
                    self._index_messages(chat,list(enumerate(messages,ordinal)),excluded,cancelled)
                    if not any(m['id'] in excluded for m in messages):
                        with self.connect() as db:db.execute('INSERT OR IGNORE INTO segments VALUES(?,?,?)',(NAMESPACE,chat['id'],segment['id']))
                ordinal+=segment['count']
            self._index_messages(chat,list(enumerate(chat['messages'],ordinal)),excluded,cancelled)

    def search(self,query,chats,excluded=(),limit=6,budget=9000,per_chat=6,cancelled=lambda:False,recent=None):
        self.local.status='idle'
        blocked=self.blocked_chats();chats=[chat for chat in chats if chat['shared'] and chat['id'] not in blocked]
        if not chats or not query.strip():return []
        if not self.embedder.available():
            self.local.status='unavailable'
            with self.lock:self.state.update(status='unavailable',error='OpenAI 키가 없어 키워드 검색을 사용합니다.')
            return []
        with self.lock:
            if time.monotonic()<self.cooldown:self.local.status='degraded';return []
            self.active+=1;self.state.update(status='indexing')
        try:
            for chat in chats:self._sync(chat,set(excluded),cancelled)
            with self.connect() as db:
                has_candidates=any(any(r[0] not in excluded for r in db.execute('SELECT DISTINCT message_id FROM chunks WHERE namespace=? AND chat_id=?',(NAMESPACE,chat['id']))) for chat in chats)
            if not has_candidates:
                self.local.status='ready'
                with self.lock:self.state.update(status='ready',last_matches=0,error=None)
                return []
            query=query[:8000]
            queries=self._vectors([query[start:start+CHUNK] for start in range(0,len(query),STRIDE)],cancelled);ranked=[]
            with self.connect() as db:
                for chat in chats:
                    # Keep only a few best windows per message; original text is read after ranking.
                    best={}
                    rows=db.execute('''SELECT c.*,d.hash,v.value FROM chunks c JOIN docs d USING(namespace,chat_id,message_id)
                        JOIN vectors v ON v.namespace=c.namespace AND v.digest=c.digest WHERE c.namespace=? AND c.chat_id=?''',(NAMESPACE,chat['id']))
                    for row in rows:
                        if cancelled() or self.stopping():raise SearchCancelled()
                        if row['message_id'] in excluded:continue
                        if recent is not None and (chat['id'],row['message_id'],row['hash']) not in recent:continue
                        values=array('f');values.frombytes(row['value'])
                        if len(values)!=DIMENSIONS or not all(math.isfinite(v) for v in values):raise ValueError('Invalid cached vector')
                        score=max(sum(a*b for a,b in zip(q,values)) for q in queries)
                        if score<MIN_SCORE:continue
                        prior=best.get(row['message_id'])
                        if not prior or score>prior[0]:best[row['message_id']]=(score,dict(row))
                    key=lambda pair:(recent.get((chat['id'],pair[1]['message_id'],pair[1]['hash']),'') if recent is not None else '',pair[0])
                    for score,row in heapq.nlargest(max(limit*4,24),best.values(),key=key):ranked.append((score,chat,row))
            sources=[];counts={};used=0;cache={}
            for score,chat,row in sorted(ranked,key=lambda r:(recent.get((r[1]['id'],r[2]['message_id'],r[2]['hash']),'') if recent is not None else '',r[0]),reverse=True):
                if len(sources)>=limit or budget-used<200:break
                if counts.get(chat['id'],0)>=per_chat:continue
                try:current,m,ordinal=self.vault.message(chat['id'],row['message_id'],cache)
                except VaultError as exc:
                    if exc.status==404:continue
                    raise
                if not current['shared'] or m['status']!='complete' or digest(m['content'])!=row['hash']:continue
                excerpt=m['content'][row['offset']:row['offset']+min(row['length'],budget-used)]
                if not excerpt:continue
                sources.append(dict(chat_id=chat['id'],message_id=m['id'],title=current['title'],role=m['role'],excerpt=excerpt,
                    message_index=ordinal,offset=row['offset'],revision=current['revision'],backed_up=ordinal<self.vault.history.count(current),
                    source_hash=row['hash'],retrieval='semantic',semantic_score=round(score,4)))
                counts[chat['id']]=counts.get(chat['id'],0)+1;used+=len(excerpt)
            self.local.status='ready'
            with self.lock:self.state.update(status='ready',last_matches=len(sources),error=None)
            return sources
        except SearchCancelled:
            self.local.status='cancelled'
            with self.lock:self.state.update(status='cancelled',error=None)
            return []
        except (APIError,sqlite3.Error,OSError,ValueError):
            # Never turn a failed semantic request into a claimed successful empty search.
            self.local.status='degraded'
            with self.lock:
                self.cooldown=time.monotonic()+60
                self.state.update(status='degraded',error='의미 검색을 완료하지 못해 키워드 검색 결과를 사용했습니다.')
            return []
        finally:
            with self.lock:self.active-=1

    def status(self):
        with self.lock:return dict(self.state,active=self.active)
