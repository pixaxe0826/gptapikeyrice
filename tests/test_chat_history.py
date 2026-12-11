"""Lossless rollover, manifest settlement, derived-index recovery and auto recall."""
from copy import deepcopy
import gzip
import json
import os
from pathlib import Path
import sqlite3
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch
from urllib import request,error
from uuid import uuid4

sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
import app
from knowledge import KnowledgeVault,VaultError,checked_chat,render_chat
from agent.store import RunStore,TERMINAL
from agent.memory import MemoryService
from agent.workspaces import Workspaces


def message(text,role='user',status='complete'):
    return dict(id=str(uuid4()),role=role,status=status,content=text)


def conversation(turns=8):
    messages=[]
    for i in range(turns):messages.extend([message('우주선 이름은 새벽고래-7319야.' if i==0 else f'관측 기록 {i}'),message(f'확인 {i}','assistant')])
    return dict(id=str(uuid4()),title='지속 대화',revision=0,shared=True,messages=messages)


def cleanup(temp):
    target=Path(temp.name).resolve()
    expected=Path(os.environ.get('GPT_TEST_TMP') or tempfile.gettempdir()).resolve()
    assert target.parent==expected
    if os.name=='nt' and not str(target).startswith('\\\\?\\'):temp.name='\\\\?\\'+str(target)
    temp.cleanup()


class HistoryStorageTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory(dir=os.environ.get('GPT_TEST_TMP'));self.root=Path(self.temp.name)
        self.vault=KnowledgeVault(self.root)
    def tearDown(self):cleanup(self.temp)
    def small(self):
        self.vault.rollover_messages=8;self.vault.retain_messages=2
    def test_rollover_repeats_in_same_chat_with_identical_original_messages_after_restart(self):
        self.small();original=conversation();saved,_=self.vault.save(original)
        self.assertEqual(saved['message_offset'],14);self.assertEqual(len(saved['messages']),2)
        self.assertTrue(self.vault.path(saved['id']).read_bytes().startswith(b'<!-- gpt-local-chat-v3 '))
        for i in range(12):
            saved['messages'].extend([message(f'추가 질문 {i}'),message(f'답변 {i}','assistant')])
            saved,_=self.vault.save(saved)
        fresh=KnowledgeVault(self.root);restored=[m for _,m in fresh.iter_messages(fresh.get(saved['id']))]
        self.assertEqual(len(restored),40);self.assertEqual(restored[0]['content'],original['messages'][0]['content'])
        self.assertEqual([m['id'] for m in restored[:16]],[m['id'] for m in original['messages']])
        self.assertEqual(restored[-2:],saved['messages'][-2:]);self.assertEqual(len(fresh.all()),1)
    def test_actual_old_message_limit_is_exceeded_without_losing_messages(self):
        original=conversation(2002);saved,_=self.vault.save(original)
        restored=[m for _,m in self.vault.iter_messages(saved)]
        self.assertEqual(len(restored),4004);self.assertEqual([m['id'] for m in restored],[m['id'] for m in original['messages']])
        self.assertLess(len(saved['messages']),720)
    def test_actual_old_character_limit_is_exceeded_and_gzip_is_lossless(self):
        original=conversation(41)
        for m in original['messages']:m['content']+='\r\n```python\nprint("한글")\n```\n'+('보존할 원문 '*6000)
        expected=[m['content'] for m in original['messages']]
        self.assertGreater(sum(map(len,expected)),3_000_000)
        saved,_=self.vault.save(original)
        self.assertEqual([m['content'] for _,m in self.vault.iter_messages(saved)],expected)
        segments=saved['history']['segments']
        self.assertLess(sum(self.vault.history.path(saved['id'],s).stat().st_size for s in segments),sum(s['raw_bytes'] for s in segments))
    def test_pending_turn_is_never_archived_and_read_offsets_cross_segment_boundary(self):
        self.small();original=conversation();original['messages'][-1]['status']='pending'
        saved,_=self.vault.save(original)
        self.assertEqual(saved['messages'][-1]['status'],'pending')
        self.assertTrue(all(m['status']!='pending' for s in saved['history']['segments'] for m in self.vault.history.read(saved,s)))
        page=self.vault.page(saved['id'],13,3)
        self.assertEqual([m['id'] for m in page['messages']],[m['id'] for m in original['messages'][13:16]])
        self.assertEqual(page['total'],16)
    def test_failed_head_commit_keeps_old_chat_and_orphan_segment_is_not_replayed(self):
        original=conversation(2);saved,_=self.vault.save(original);before=self.vault.path(saved['id']).read_bytes()
        self.small();saved['messages'].extend(conversation(3)['messages'])
        with patch('knowledge.atomic_text',side_effect=OSError('simulated disk failure')):
            with self.assertRaises(OSError):self.vault.save(saved)
        self.assertEqual(self.vault.path(saved['id']).read_bytes(),before)
        self.assertEqual(len(list(self.vault.iter_messages(self.vault.get(saved['id'])))),4)
        self.assertTrue(list(self.vault.history.root.rglob('*.gz')))
        retry,_=self.vault.save(saved)
        self.assertEqual(len(list(self.vault.iter_messages(retry))),10)
    def test_corrupt_segment_fails_explicitly_and_does_not_modify_the_source(self):
        self.small();saved,_=self.vault.save(conversation());s=saved['history']['segments'][0]
        path=self.vault.history.path(saved['id'],s);path.write_bytes(b'corrupt original')
        with self.assertRaises(VaultError) as raised:self.vault.message(saved['id'],conversation()['messages'][0]['id'])
        # Search reads a matching original and verifies its checksum.
        with self.assertRaises(VaultError):self.vault.search('우주선',only=saved['id'])
        self.assertEqual(path.read_bytes(),b'corrupt original')
    def test_missing_or_unavailable_index_rebuilds_or_falls_back_to_originals(self):
        self.small();saved,_=self.vault.save(conversation())
        with self.vault.history.connect() as db:db.execute('DROP TABLE text_index')
        found=self.vault.search('우주선 이름',only=saved['id']);self.assertTrue(found[0]['backed_up'])
        with patch.object(self.vault.history,'connect',side_effect=sqlite3.OperationalError('index unavailable')):
            found=self.vault.search('우주선 이름',only=saved['id'])
            self.assertIn('새벽고래',found[0]['excerpt'])
    def test_stale_offset_and_archived_id_replay_are_rejected_without_rewriting_head(self):
        self.small();original=conversation();saved,_=self.vault.save(original);before=self.vault.path(saved['id']).read_bytes()
        stale=dict(saved,message_offset=0)
        with self.assertRaises(VaultError):self.vault.save(stale)
        saved['messages'].append(original['messages'][0])
        with self.assertRaises(VaultError):self.vault.save(saved)
        self.assertEqual(self.vault.path(saved['id']).read_bytes(),before)
    def test_memory_provenance_survives_rollover_and_full_export_includes_archived_code(self):
        original=conversation(2);saved,_=self.vault.save(original)
        store=RunStore(self.root);projects=Workspaces(store,self.root,self.root/'app');memory=MemoryService(store,self.vault,projects)
        fact=memory.upsert('global',None,'spacecraft',original['messages'][0]['content'],source_chat_id=saved['id'],source_message_id=saved['messages'][0]['id'],evidence=saved['messages'][0]['content'])
        self.small();saved['messages'].extend(conversation(5)['messages']);saved,_=self.vault.save(saved)
        self.assertEqual(memory.all()[0]['id'],fact['id'])
        exported=b''.join(self.vault.export(saved['id'])).decode('utf-8')
        self.assertIn(original['messages'][0]['content'],exported);self.assertIn(saved['messages'][-1]['content'],exported)
    def test_delete_removes_retrieval_but_preserves_compressed_originals(self):
        self.small();saved,_=self.vault.save(conversation());paths=[self.vault.history.path(saved['id'],s) for s in saved['history']['segments']]
        self.vault.archive([dict(id=saved['id'],revision=saved['revision'])])
        self.assertEqual(self.vault.search('우주선'),[]);self.assertTrue(all(p.exists() for p in paths))


class RecallTransport:
    def __init__(self):self.requests=[]
    def generate(self,history,config,tools,instructions,on_delta,cancelled,set_upstream,**kwargs):
        self.requests.append((deepcopy(history),instructions))
        recalled=json.loads(next(item['content'] for item in history if item.get('role') == 'developer').rsplit('\n',1)[-1])
        source=next(s for s in recalled['sources'] if '새벽고래-7319' in s['excerpt'])
        ref=recalled['evidence'][recalled['sources'].index(source)]
        call=dict(type='function_call',call_id=str(uuid4()),name='finish_answer',arguments=json.dumps(dict(sections=[
            dict(text='말씀하신 우주선 이름은 새벽고래-7319입니다.',kind='observed',evidence=[dict(id=ref['id'],quote='우주선 이름은 새벽고래-7319야.',historical=False)])])))
        return dict(id='resp_'+str(uuid4()),model=config['model'],usage=dict(input_tokens=10,output_tokens=10,total_tokens=20),items=[call],calls=[call],text='')


class HistoryHTTPTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory(dir=os.environ.get('GPT_TEST_TMP'));self.server=app.ChatServer(0,Path(self.temp.name))
        self.server.agent.router.organizer.set_enabled(False)
        self.server.agent.router.projects.policy.configure({'execution':{'evidence_level':'strict'}})
        self.server.vault.rollover_messages=8;self.server.vault.retain_messages=2
        self.transport=RecallTransport();self.server.agent.transport=self.transport
        self.thread=threading.Thread(target=self.server.serve_forever,daemon=True);self.thread.start()
        self.opener=request.build_opener(request.ProxyHandler({}))
    def tearDown(self):self.server.shutdown();self.server.server_close();self.thread.join(3);cleanup(self.temp)
    def call(self,path,body=None):
        req=request.Request(self.server.origin+path,data=json.dumps(body).encode() if body is not None else None,
            headers={'Origin':self.server.origin,'X-GPT-Request':'1','Content-Type':'application/json'})
        with self.opener.open(req,timeout=10) as r:return json.load(r)
    def test_model_automatically_recalls_archived_fact_absent_from_current_context(self):
        original=conversation();chat=self.call('/api/chats/save',{'chat':original})['chat']
        chat['messages'].extend([message('전에 말한 우주선 이름이 뭐였지?'),message('','assistant','pending')])
        chat=self.call('/api/chats/save',{'chat':chat})['chat']
        run=self.call('/api/runs',dict(chat_id=chat['id'],answer_id=chat['messages'][-1]['id'],revision=chat['revision']))['run']
        deadline=time.monotonic()+10
        while time.monotonic()<deadline:
            result=self.server.agent.store.get(run['id'])
            if result['status'] in TERMINAL:break
            time.sleep(.03)
        self.assertEqual(result['status'],'completed',result['note'])
        self.assertNotIn('새벽고래',json.dumps([i for i in self.transport.requests[0][0] if i.get('role')!='developer'],ensure_ascii=False))
        self.assertIn('새벽고래',self.transport.requests[0][0][0]['content']);self.assertIn('새벽고래',result['content'])
        self.assertTrue(any(e['type']=='history.recalled' for e in self.server.agent.store.events(run['id'])))
        self.assertEqual(self.server.vault.get(chat['id'])['messages'][-1]['status'],'complete')
    def test_old_source_link_pagination_and_export_read_full_original(self):
        original=conversation();chat=self.call('/api/chats/save',{'chat':original})['chat']
        opened=self.call('/api/chats/get?id='+chat['id']+'&message_id='+original['messages'][0]['id'])
        self.assertEqual(opened['history_page']['messages'][0]['id'],original['messages'][0]['id'])
        self.assertEqual(self.call('/api/chats/history?id='+chat['id']+'&offset=0&limit=2')['messages'][0]['content'],original['messages'][0]['content'])
        with self.opener.open(self.server.origin+'/api/chats/export?id='+chat['id']) as r:exported=r.read().decode('utf-8')
        self.assertIn(original['messages'][0]['content'],exported);self.assertIn(original['messages'][-1]['content'],exported)
    def test_legacy_chat_is_split_before_browser_load_and_active_chat_is_left_alone(self):
        original=checked_chat(conversation());original.update(revision=1,updated_at='2026-12-04T00:00:00+00:00')
        path=self.server.vault.path(original['id']);path.parent.mkdir(exist_ok=True)
        path.write_bytes(render_chat(original).encode('utf-8'))
        self.server.active_chats.add(original['id'])
        try:self.assertNotIn('history',self.call('/api/chats/get?id='+original['id'])['chat'])
        finally:self.server.active_chats.remove(original['id'])
        loaded=self.call('/api/chats/get?id='+original['id'])['chat']
        self.assertEqual(loaded['message_offset'],14);self.assertEqual(loaded['updated_at'],original['updated_at'])
        self.assertEqual([m['content'] for _,m in self.server.vault.iter_messages(loaded)],[m['content'] for m in original['messages']])
    def test_recall_checks_the_actual_context_after_compaction(self):
        self.server.vault.rollover_messages=1000
        self.server.agent.router.compact=lambda history,*args:[history[-1]]
        self.test_model_automatically_recalls_archived_fact_absent_from_current_context()


if __name__=='__main__':unittest.main()
