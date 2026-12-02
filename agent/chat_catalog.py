"""Presentation metadata, independent of transcript revisions and running answers."""
from provider import APIError
from .store import now

class ChatCatalog:
    def __init__(self,store):
        self.store=store
        with store.connect() as db:
            db.execute('''CREATE TABLE IF NOT EXISTS chat_preferences(
                chat_id TEXT PRIMARY KEY,title TEXT,pinned INTEGER,archived INTEGER,version INTEGER,updated_at TEXT)''')
    def preferences(self,chat_id):
        with self.store.connect() as db:row=db.execute('SELECT * FROM chat_preferences WHERE chat_id=?',(chat_id,)).fetchone()
        return dict(row) if row else dict(chat_id=chat_id,title='',pinned=0,archived=0,version=0)
    def archived(self,chat_id):return bool(self.preferences(chat_id)['archived'])
    def apply(self,chat,prefs=None):
        prefs=prefs if prefs is not None else self.preferences(chat['id'])
        return dict(chat,title=prefs.get('title') or chat['title'],pinned=bool(prefs.get('pinned',0)),
                    archived=bool(prefs.get('archived',0)),preference_version=prefs.get('version',0))
    def listing(self,chats,archived=False,brief=False):
        with self.store.connect() as db:prefs={r['chat_id']:dict(r) for r in db.execute('SELECT * FROM chat_preferences')}
        rows=[self.apply(chat,prefs.get(chat['id'],{})) for chat in chats if archived is None or bool(prefs.get(chat['id'],{}).get('archived',False))==archived]
        rows.sort(key=lambda c:(c['pinned'],c['updated_at']),reverse=True)
        if brief:rows=[{k:c[k] for k in ('id','title','revision','updated_at','pinned','archived','preference_version')} for c in rows]
        return rows
    def update(self,chat,changes,expected_version):
        if not isinstance(changes,dict) or not changes or set(changes)-{'title','pinned','archived'}:raise APIError('변경할 대화 설정을 확인하세요.')
        if type(expected_version) is not int or expected_version<0:raise APIError('대화 설정 버전을 확인하세요.')
        if 'title' in changes and (not isinstance(changes['title'],str) or not 1<=len(changes['title'].strip())<=200):raise APIError('제목은 1~200자로 입력하세요.')
        for key in ('pinned','archived'):
            if key in changes and type(changes[key]) is not bool:raise APIError('대화 설정을 확인하세요.')
        with self.store.connect() as db:
            db.execute('BEGIN IMMEDIATE');row=db.execute('SELECT * FROM chat_preferences WHERE chat_id=?',(chat['id'],)).fetchone()
            prefs=dict(row) if row else dict(chat_id=chat['id'],title='',pinned=0,archived=0,version=0)
            if prefs['version']!=expected_version:raise APIError('다른 창에서 대화 설정이 변경됐습니다. 새로고침 후 다시 시도하세요.',409)
            prefs.update(changes);prefs['title']=prefs['title'].strip();prefs['version']+=1
            db.execute('INSERT OR REPLACE INTO chat_preferences VALUES(?,?,?,?,?,?)',
                (chat['id'],prefs['title'],int(prefs['pinned']),int(prefs['archived']),prefs['version'],now()))
        presented=self.apply(chat,prefs)
        return {k:presented[k] for k in ('id','title','pinned','archived','preference_version')}
