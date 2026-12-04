"""Immutable gzip Markdown segments; the live Markdown is the atomic manifest.

The contentless FTS index is derived. Original text lives only in the segment,
not in a second uncompressed database copy. No model calls or new dependencies.
"""
import gzip
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import tempfile
import zlib
from contextlib import contextmanager

from knowledge import VaultError,identifier,parse_chat,render_chat,normalize,words

MAX_RAW=16_000_000


def checked_history(value):
    if not isinstance(value,dict) or value.get('version')!=1 or not isinstance(value.get('segments'),list):
        raise VaultError('대화 보관 목록을 확인하세요.',422)
    if len(value['segments'])>100000:raise VaultError('대화 보관 목록이 너무 큽니다.',413)
    segments=[];seen=set()
    for row in value['segments']:
        if not isinstance(row,dict) or not re.fullmatch('[a-f0-9]{64}',str(row.get('id',''))):raise VaultError('보관 파일 식별자를 확인하세요.',422)
        if row['id'] in seen:raise VaultError('중복된 대화 보관 파일입니다.',422)
        if any(type(row.get(k)) is not int or row[k]<1 for k in ('count','raw_bytes')) or not 0<=row.get('chars',-1)<=3_000_000 or row['raw_bytes']>MAX_RAW or row['count']>4000:
            raise VaultError('대화 보관 파일 크기를 확인하세요.',422)
        segments.append({k:row[k] for k in ('id','count','chars','raw_bytes')});seen.add(row['id'])
    return dict(version=1,segments=segments)


class HistoryStore:
    def __init__(self,vault):
        self.vault=vault;self.root=vault.root/'chat-archives';self.index=vault.root/'history-index'/'search.sqlite3'
    @staticmethod
    def count(chat):return sum(s['count'] for s in chat.get('history',{}).get('segments',[]))
    def path(self,chat_id,segment):
        base=self.root/identifier(chat_id)
        path=base/(segment['id']+'.md.gz')
        boundary=self.vault.root
        if os.name=='nt' and not str(path).startswith('\\\\?\\'):
            path=Path('\\\\?\\'+str(path.absolute()))
            boundary=Path('\\\\?\\'+str(boundary.absolute()))
        if self.root.is_symlink() or path.parent.is_symlink() or path.is_symlink() or not path.resolve().is_relative_to(boundary.resolve()):
            raise VaultError('대화 보관 경로가 올바르지 않습니다.',403)
        return path
    def read(self,chat,segment):
        path=self.path(chat['id'],segment)
        try:
            if path.stat().st_size>MAX_RAW:raise ValueError('Oversized segment')
            with gzip.open(path,'rb') as stream:raw=stream.read(MAX_RAW+1)
            if len(raw)!=segment['raw_bytes'] or len(raw)>MAX_RAW or hashlib.sha256(raw).hexdigest()!=segment['id']:raise ValueError('Segment checksum')
            part=parse_chat(raw.decode('utf-8'))
            if part['id']!=chat['id'] or len(part['messages'])!=segment['count']:raise ValueError('Segment identity')
            return part['messages']
        except (OSError,ValueError,EOFError,UnicodeError,zlib.error) as exc:
            raise VaultError('보관된 대화 원문을 읽지 못했습니다. 파일은 변경하지 않았습니다.',422) from exc
    def write(self,chat,messages):
        part={k:v for k,v in chat.items() if k not in ('history','message_offset','messages')}
        part['messages']=messages
        raw=render_chat(part).encode('utf-8')
        if len(raw)>MAX_RAW:raise VaultError('하나의 대화 묶음이 너무 큽니다. 메시지를 나눠 주세요.',413)
        segment=dict(id=hashlib.sha256(raw).hexdigest(),count=len(messages),chars=sum(len(m['content']) for m in messages),raw_bytes=len(raw))
        path=self.path(chat['id'],segment);path.parent.mkdir(parents=True,exist_ok=True)
        if not path.exists():
            temporary=None
            try:
                with tempfile.NamedTemporaryFile(dir=path.parent,delete=False) as stream:
                    temporary=Path(stream.name);stream.write(gzip.compress(raw,compresslevel=6,mtime=0));stream.flush();os.fsync(stream.fileno())
                os.replace(temporary,path)
            finally:
                if temporary and temporary.exists():temporary.unlink()
        if self.read(chat,segment)!=messages:raise VaultError('보관 원문 확인에 실패했습니다.',422)
        return segment
    def split(self,chat):
        messages=chat['messages'];count=len(messages);sizes=[len(m['content']) for m in messages]
        if count<self.vault.rollover_messages and sum(sizes)<self.vault.rollover_chars:return chat
        # A user turn includes its answers. Never move a pending message to history.
        pending=next((i for i,m in enumerate(messages) if m['status']=='pending'),count)
        boundaries=[i for i,m in enumerate(messages) if i and m['role']=='user' and i<=pending]
        if not any(m['role']=='user' for m in messages):boundaries=list(range(1,min(pending+1,count)))
        if not boundaries:return chat
        suffix=sum(sizes);cut=None
        for i in range(count):
            if i in boundaries and count-i<=self.vault.retain_messages and suffix<=self.vault.retain_chars:
                cut=i;break
            suffix-=sizes[i]
        if cut is None:cut=boundaries[-1]  # A large latest turn stays intact.
        prefix=messages[:cut]
        chunks=[];start=0
        for end in [i for i in boundaries if i<cut]+[cut]:
            if end-start>360 or sum(sizes[start:end])>300000:
                prior=next((b for b in reversed(boundaries) if start<b<end),None)
                if prior:chunks.append(prefix[start:prior]);start=prior
        if start<cut:chunks.append(prefix[start:cut])
        history=dict(version=1,segments=list(chat.get('history',{}).get('segments',[])))
        for chunk in chunks:history['segments'].append(self.write(chat,chunk))
        return dict(chat,messages=messages[cut:],history=history,message_offset=self.count(dict(history=history)))
    def iter_messages(self,chat):
        offset=0
        for segment in chat.get('history',{}).get('segments',[]):
            for index,message in enumerate(self.read(chat,segment),offset):yield index,message
            offset+=segment['count']
        for index,message in enumerate(chat['messages'],offset):yield index,message
    def page(self,chat,offset,limit):
        total=self.count(chat)+len(chat['messages'])
        if type(offset) is not int or offset<0 or type(limit) is not int or not 1<=limit<=4000:raise VaultError('대화 기록 범위를 확인하세요.')
        end=min(offset+limit,total);result=[];start=0
        for segment in chat.get('history',{}).get('segments',[]):
            stop=start+segment['count']
            if start<end and stop>offset:result.extend(self.read(chat,segment)[max(0,offset-start):end-start])
            start=stop
        if end>start:result.extend(chat['messages'][max(0,offset-start):end-start])
        return dict(messages=result,total=total,offset=offset,next_offset=end if end<total else None)
    @contextmanager
    def connect(self):
        if self.index.is_symlink() or self.index.parent.is_symlink() or not self.index.resolve().is_relative_to(self.vault.root.resolve()):raise OSError('Unsafe derived history index path')
        self.index.parent.mkdir(parents=True,exist_ok=True)
        db=sqlite3.connect(self.index,timeout=15);db.row_factory=sqlite3.Row
        had_fts=bool(db.execute("SELECT 1 FROM sqlite_master WHERE name='text_index'").fetchone())
        db.executescript('''CREATE TABLE IF NOT EXISTS segments(chat_id TEXT,id TEXT,PRIMARY KEY(chat_id,id));
            CREATE TABLE IF NOT EXISTS refs(id INTEGER PRIMARY KEY,chat_id TEXT,segment TEXT,position INTEGER,ordinal INTEGER,message_id TEXT,role TEXT,UNIQUE(chat_id,segment,position));
            CREATE INDEX IF NOT EXISTS refs_message ON refs(chat_id,message_id);
            CREATE VIRTUAL TABLE IF NOT EXISTS text_index USING fts5(text,content='');''')
        if not had_fts:db.executescript('DELETE FROM refs; DELETE FROM segments;')
        try:
            yield db
            db.commit()
        except Exception:
            db.rollback();raise
        finally:db.close()
    def sync(self,chat):
        if not chat.get('history'):return
        with self.connect() as db:
            start=0
            for segment in chat['history']['segments']:
                if not db.execute('SELECT 1 FROM segments WHERE chat_id=? AND id=?',(chat['id'],segment['id'])).fetchone():
                    for pos,m in enumerate(self.read(chat,segment)):
                        row=db.execute('INSERT INTO refs(chat_id,segment,position,ordinal,message_id,role) VALUES(?,?,?,?,?,?)',
                            (chat['id'],segment['id'],pos,start+pos,m['id'],m['role']))
                        material=' '.join(words(m['content'])+re.findall(r'\w+',normalize(m['content'])))
                        db.execute('INSERT INTO text_index(rowid,text) VALUES(?,?)',(row.lastrowid,material))
                    db.execute('INSERT INTO segments VALUES(?,?)',(chat['id'],segment['id']))
                start+=segment['count']
    def find(self,chat,message_id,cache=None):
        identifier(message_id)
        for i,m in enumerate(chat['messages'],self.count(chat)):
            if m['id']==message_id:return i,m
        valid={s['id']:s for s in chat.get('history',{}).get('segments',[])}
        if not valid:raise VaultError('메시지를 찾을 수 없습니다.',404)
        try:
            self.sync(chat)
            with self.connect() as db:rows=db.execute('SELECT * FROM refs WHERE chat_id=? AND message_id=?',(chat['id'],message_id)).fetchall()
            for row in rows:
                if row['segment'] not in valid:continue
                key=('segment',chat['id'],row['segment'])
                if cache is not None and key in cache:messages=cache[key]
                else:
                    messages=self.read(chat,valid[row['segment']])
                    if cache is not None:cache[key]=messages
                m=messages[row['position']]
                if m['id']==message_id:return row['ordinal'],m
            raise VaultError('메시지를 찾을 수 없습니다.',404)
        except (sqlite3.Error,OSError):pass
        for i,m in self.iter_messages(chat):
            if m['id']==message_id:return i,m
        raise VaultError('메시지를 찾을 수 없습니다.',404)
    def candidates(self,chat,query_terms,recent=None):
        valid={s['id']:s for s in chat.get('history',{}).get('segments',[])}
        if not valid:return []
        try:
            self.sync(chat)
            expression=' OR '.join('"'+word.replace('"','""')+'"*' for word in sorted(query_terms)[:40])
            if not expression:return []
            with self.connect() as db:
                sql='SELECT r.* FROM text_index JOIN refs r ON r.id=text_index.rowid WHERE text_index MATCH ? AND r.chat_id=?'
                rows=db.execute(sql+(' ORDER BY bm25(text_index) LIMIT 100' if recent is None else ''),(expression,chat['id'])).fetchall()
            if recent is not None:
                dates={}
                for (cid,mid,_),stamp in recent.items():
                    if cid==chat['id']:dates[mid]=max(dates.get(mid,''),stamp)
                rows=sorted((r for r in rows if r['message_id'] in dates),key=lambda r:dates[r['message_id']],reverse=True)[:100]
            result=[];loaded={}
            for row in rows:
                if row['segment'] not in valid:continue
                if row['segment'] not in loaded:loaded[row['segment']]=self.read(chat,valid[row['segment']])
                result.append((row['ordinal'],loaded[row['segment']][row['position']]))
            return result
        except (sqlite3.Error,OSError):
            # A failed derived index is not an empty history.
            return [(i,m) for i,m in self.iter_messages(chat) if i<self.count(chat)]
