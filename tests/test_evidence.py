"""Real project sources, immutable quotes, scoped permissions and native finalization."""
import json
import os
from pathlib import Path
import sys
import tempfile
import time
from types import SimpleNamespace as NS
import unittest
from unittest.mock import patch
from uuid import uuid4

sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
import app
from provider import APIError


class EvidenceTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory(dir=os.environ.get('GPT_TEST_TMP'));self.base=Path(self.temp.name)
        self.server=app.ChatServer(0,self.base/'data');self.router=self.server.agent.router
        self.project=self.router.projects.create('source project');self.root=Path(self.project['root'])
        self.file=self.root/'rules.md';self.file.write_text('# Rules\nMaximum rounds: 200.\nLanguage: Korean.\n',encoding='utf-8')
        self.chat={'id':str(uuid4()),'title':'evidence test','revision':0,'shared':False,'model':'gpt-6.1-sol','reasoning_effort':'xhigh','messages':[
            {'id':str(uuid4()),'role':'user','content':'check rules','status':'complete'},
            {'id':str(uuid4()),'role':'assistant','content':'','status':'pending'}]}
        self.chat,_=self.server.vault.save(self.chat)
        cfg={'model':'gpt-6.1-sol','reasoning_effort':'xhigh','max_output_tokens':128000,'max_steps':10,
             'use_knowledge':False,'source_message_id':self.chat['messages'][0]['id'],'prompt':'check rules'}
        self.run,_=self.server.agent.store.create(self.chat['id'],self.chat['messages'][-1]['id'],str(uuid4()),cfg,
            [{'role':'user','content':'check rules'}],self.project['id'])
    def tearDown(self):self.server.server_close();self.temp.cleanup()
    def observe(self,name,args,result=None,status='succeeded'):
        if result is None:result=self.router.execute(name,args,self.run,lambda:False)
        return self.router.record_evidence(name,args,result,self.run,str(uuid4()),status)
    def file_source(self):
        return self.observe('read_file',{'path':'rules.md','offset':2,'limit':2})['evidence'][0]['id']
    def section(self,sid,text='Maximum rounds: 200.',kind='observed',historical=False,quote='Maximum rounds: 200.'):
        return {'text':text,'kind':kind,'evidence':[{'id':sid,'quote':quote,'historical':historical}]}
    def publish(self,result):
        self.chat['messages'][-1].update(content=result['answer'],status='complete')
        self.chat,_=self.server.vault.save(self.chat)

    def test_actual_quote_has_precise_lines_snapshot_and_answer_binding(self):
        sid=self.file_source();result=self.router.evidence.finish(self.run,[self.section(sid)])
        self.publish(result)
        self.assertIn('rules.md#L2-L2',result['answer']);self.assertIn('Maximum rounds: 200.',result['answer'])
        audit=self.router.evidence.audit(self.chat['id'],self.chat['messages'][-1]['id'])
        self.assertTrue(audit['answer_current']);self.assertEqual(audit['quote_mismatches'],0)
        self.assertEqual(audit['items'][0]['locator'],'2~2행')
        self.assertEqual(audit['semantic_verification'],'not_performed')
        self.assertTrue(audit['permission']['automatic']);self.assertEqual(audit['permission']['root'],str(self.root))

    def test_forged_id_quote_and_unread_web_link_are_rejected(self):
        sid=self.file_source()
        for section in (self.section('ev_'+'0'*24),self.section(sid,quote='FORGED QUOTE'),
                        self.section(sid,text='[fake source](https://unread.invalid/)')):
            with self.assertRaises(APIError):self.router.evidence.finish(self.run,[section])
        with self.assertRaises(APIError):self.router.evidence.finish(self.run,[{'text':'claim','kind':'observed','evidence':[]}])

    def test_changed_file_requires_explicit_historical_reference_and_preserves_snapshot(self):
        sid=self.file_source();self.file.write_text('Maximum rounds: 999.\n',encoding='utf-8')
        with self.assertRaises(APIError):self.router.evidence.finish(self.run,[self.section(sid)])
        result=self.router.evidence.finish(self.run,[self.section(sid,historical=True)])
        self.assertIn('이전 버전',result['answer']);self.assertIn('200',self.router.evidence.get(sid)['snapshot'])

    def test_search_summary_is_not_mislabeled_as_original_page(self):
        text='Minimum GPA is 3.0.'
        found=self.observe('web_search',{'query':'GPA'},dict(text=text,sources=[{'url':'https://example.com/rules','title':'Rules'}]))
        sid=found['evidence'][0]['id']
        with self.assertRaises(APIError):self.router.evidence.finish(self.run,[self.section(sid,text,quote=text)])
        result=self.router.evidence.finish(self.run,[self.section(sid,text,kind='inference',quote=text)])
        self.assertIn('검색 요약/원문 미확인',result['answer']);self.assertIn('추론',result['answer'])
        page=self.observe('fetch_url',{'url':'https://example.com/rules'},dict(url='https://example.com/rules',title='Rules',
            http_status=200,text=text,fetched_at='2026-12-02T00:00:00Z'))['evidence'][0]['id']
        result=self.router.evidence.finish(self.run,[self.section(page,text,quote=text)])
        self.assertIn('[사이트](https://example.com/rules)',result['answer'])
        no_sources=self.observe('web_search',{'query':'GPA'},dict(text=text,sources=[]))['evidence'][0]['id']
        with self.assertRaises(APIError):self.router.evidence.finish(self.run,[self.section(no_sources,text,quote=text)])

    def test_secret_and_outside_documents_cannot_be_auto_granted(self):
        (self.root/'auth.json').write_text('PRIVATE',encoding='utf-8')
        outside=self.base/'outside.md';outside.write_text('PRIVATE',encoding='utf-8')
        for path in ('auth.json',str(outside),'../../outside.md'):
            with self.assertRaises(APIError):self.router.evidence.read_document(self.project['id'],path,'1행')
        sid=self.file_source();other=self.router.projects.create('other project')
        foreign=dict(self.run,id=str(uuid4()),chat_id=str(uuid4()),project_id=other['id'])
        with self.assertRaises(APIError):self.router.evidence.get(sid,foreign)

    def test_document_page_location_and_no_model_call(self):
        import pymupdf
        pdf=pymupdf.open();pdf.new_page().insert_text((50,50),'Deadline May 1.');pdf.save(self.root/'rules.pdf');pdf.close()
        result=self.observe('read_document',{'path':'rules.pdf','locator':'1페이지'})
        sid=result['evidence'][0]['id']
        answer=self.router.evidence.finish(self.run,[self.section(sid,'The deadline is May 1.',quote='Deadline May 1.')])
        self.assertIn('rules.pdf · 1페이지',answer['answer'])
        self.assertEqual(self.router.evidence.get(sid)['metadata']['page'],1)
        self.assertEqual(self.server.usage.summary()['requests'],0)

    def test_preview_freshness_does_not_hydrate_cloud_only_source(self):
        source=self.router.evidence.get(self.file_source())
        with patch('integrations.hallucheck.permissions.is_cloud_only_file',return_value=True),\
             patch.object(Path,'read_bytes',side_effect=AssertionError('must not hydrate cloud content')):
            self.assertFalse(self.router.evidence.current(source))

    def test_printed_pdf_page_and_physical_page_are_resolved_per_quote(self):
        import pymupdf
        pdf=pymupdf.open()
        for text in ('Cover','Preface','Deadline May 1.'):
            pdf.new_page().insert_text((50,50),text)
        pdf.set_page_labels([{'startpage':0,'prefix':'','style':'r','firstpagenum':1},
                             {'startpage':2,'prefix':'','style':'D','firstpagenum':1}])
        pdf.save(self.root/'numbered.pdf');pdf.close()
        result=self.observe('read_document',{'path':'numbered.pdf','locator':'1페이지'})
        sid=result['evidence'][0]['id']
        reply=self.router.evidence.finish(self.run,[self.section(sid,'Deadline is May 1.',quote='Deadline May 1.'),
            self.section(sid,'The cover is present.',quote='Cover')])
        self.assertIn('numbered.pdf · 3페이지',reply['answer']);self.assertIn('numbered.pdf · 1페이지',reply['answer'])

    def test_corrupt_document_is_an_explicit_tool_error(self):
        (self.root/'broken.docx').write_bytes(b'NOT_AN_OFFICE_DOCUMENT')
        with self.assertRaises(APIError) as caught:self.router.evidence.read_document(self.project['id'],'broken.docx','1페이지')
        self.assertEqual(caught.exception.status,422)

    def test_long_answer_is_preserved_and_source_preview_is_separate_from_check_limit(self):
        answer=self.router.evidence.finish(self.run,[{'text':'x'*150000,'kind':'unverified','evidence':[]}])
        self.publish(answer)
        value=self.router.verification.source({'chat_id':self.chat['id'],'message_id':self.chat['messages'][-1]['id']})
        self.assertGreater(len(value[-1]),120000)
        with self.assertRaises(APIError):self.router.verification.start({'chat_id':self.chat['id'],
            'message_id':self.chat['messages'][-1]['id'],'mode':'local'})

    def test_origin_project_auto_permission_survives_workspace_switch(self):
        result=self.router.evidence.finish(self.run,[self.section(self.file_source())]);self.publish(result)
        other=self.router.projects.create('later editor');self.router.projects.for_chat(other['id'],self.chat['id'])
        job=self.router.verification.start({'chat_id':self.chat['id'],'message_id':self.chat['messages'][-1]['id'],
            'mode':'local','project_id':other['id']},inline=True)
        self.assertEqual(job['status'],'completed',job['error']);self.assertEqual(job['project_id'],self.project['id'])
        self.assertEqual(job['result']['permission']['root'],str(self.root))
        self.assertEqual(job['result']['provenance']['quote_mismatches'],0)
        self.assertEqual(self.server.usage.summary()['requests'],0)

    def test_command_outcome_and_failure_are_preserved_without_secrets(self):
        result=self.observe('run_command',{'argv':[sys.executable,'-c','print("Ran 3 tests")'],'cwd':'.','timeout_seconds':10,'background':False})
        sid=result['evidence'][0]['id'];source=self.router.evidence.get(sid)
        self.assertIn('exit_code=0',source['snapshot']);self.assertIn('Ran 3 tests',source['snapshot'])
        failed=self.observe('fetch_url',{},result={'error':'DNS failed'},status='failed')
        self.assertEqual(self.router.evidence.get(failed['evidence'][0]['id'])['metadata']['tool_status'],'failed')

    def test_native_finishes_in_two_rounds_with_durable_sources_and_no_extra_model(self):
        self.run_native('grounded')
    def test_missing_grounds_is_corrected_without_repeating_read(self):
        self.run_native('repair')
    def test_plain_unsupported_final_cannot_complete(self):
        self.run_native('refuse')

    def test_source_snapshots_survive_service_recreation_and_keep_scope(self):
        from agent.evidence import Evidence
        sid=self.file_source();old=self.router.evidence.get(sid)
        self.router.evidence=Evidence(self.router)
        self.assertEqual(self.router.evidence.get(sid)['snapshot_hash'],old['snapshot_hash'])
        self.server.agent.store.transition(self.run['id'],'completed')
        later,_=self.server.agent.store.create(self.chat['id'],str(uuid4()),str(uuid4()),self.run['config'],[],self.project['id'])
        self.assertEqual(self.router.evidence.get(sid,later)['id'],sid)
        self.assertTrue(self.router.evidence.listing(later)['total'])

    def test_unobserved_new_task_still_requires_explicit_unverified_finish(self):
        self.router.projects.configure(self.project['id'], {'evidence_level': 'strict'})
        self.run['config'].update(self.router.run_config(self.project['id']))
        self.server.agent.store.update(self.run['id'], config=self.run['config'])
        calls=[]
        def generate(history,config,*args,**kwargs):
            calls.append(1)
            if len(calls)==1:return {'id':str(uuid4()),'model':config['model'],'items':[],'calls':[],'text':'Unverified assertion','usage':{}}
            call={'type':'function_call','name':'finish_answer','call_id':str(uuid4()),'arguments':json.dumps({'sections':[
                {'text':'No independent source was checked.','kind':'unverified','evidence':[]}]})}
            return {'id':str(uuid4()),'model':config['model'],'items':[call],'calls':[call],'text':'','usage':{}}
        self.server.agent.transport=NS(generate=generate);self.server.agent.execute(self.run['id'])
        result=self.server.agent.store.get(self.run['id'])
        self.assertEqual(result['status'],'completed',result['note']);self.assertIn('미확인',result['content'])
        self.assertEqual(len(calls),2)

    def test_plain_greeting_finishes_without_retry(self):
        calls = []
        def generate(history, config, *args, **kwargs):
            calls.append(history[:])
            return {'id':str(uuid4()), 'items':[], 'calls':[], 'text':'안녕하세요!', 'usage':{}}
        self.server.agent.transport = NS(generate=generate)
        self.server.agent.execute(self.run['id'])
        final = self.server.agent.store.public(self.run['id'])
        self.assertEqual((final['status'], final['content'], final['step']), ('completed', '안녕하세요!', 1))
        self.assertEqual(final['decisions']['evidence_level'], 'none')
        self.assertEqual(len(calls), 1)

    def test_research_and_verification_requests_select_strict(self):
        from agent.evidence import evidence_level
        for prompt in ('이 주장을 검증해 줘.', '원문과 출처를 보여 줘.', 'Verify this claim.'):
            with self.subTest(prompt=prompt):
                self.assertEqual(evidence_level({'prompt': prompt, 'evidence_level': 'auto'}), 'strict')
        self.assertEqual(evidence_level({'prompt': 'hello.py를 실행해서 출력이 맞는지 확인해 줘.'}), 'auto')

    def test_auto_links_tool_evidence_without_a_structured_final_round(self):
        self.run_native('auto')

    def run_native(self,mode):
        if mode != 'auto':
            self.router.projects.configure(self.project['id'], {'evidence_level': 'strict'})
            self.run['config'].update(self.router.run_config(self.project['id']))
            self.server.agent.store.update(self.run['id'], config=self.run['config'])
        seen=[];quality=[]
        def generate(history,config,*args,**kwargs):
            seen.append(history);quality.append((config['model'],config['reasoning_effort'],config['max_output_tokens']))
            outputs=[json.loads(x['output']) for x in history if x.get('type')=='function_call_output']
            if not outputs:spec=('read_file',{'path':'rules.md','offset':2,'limit':1})
            elif mode in ('auto','refuse') or mode=='repair' and len(seen)==2:
                return {'id':str(uuid4()),'model':config['model'],'items':[],'calls':[],'text':'Unsupported plain answer','usage':{}}
            else:spec=('finish_answer',{'sections':[self.section(outputs[0]['evidence'][0]['id'])]})
            call={'type':'function_call','name':spec[0],'call_id':str(uuid4()),'arguments':json.dumps(spec[1])}
            return {'id':str(uuid4()),'model':config['model'],'items':[call],'calls':[call],'text':'','usage':{}}
        self.server.agent.transport=NS(generate=generate);self.server.agent.execute(self.run['id'])
        final=self.server.agent.store.get(self.run['id'])
        self.assertEqual(final['status'],'failed' if mode=='refuse' else 'completed',final['note'])
        if mode=='refuse':self.assertIn('근거가 누락',final['note'])
        else:self.assertIn('/api/evidence/',final['content'])
        with self.server.agent.store.connect() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM tool_calls WHERE run_id=? AND name='read_file'",(self.run['id'],)).fetchone()[0],1)
        self.assertEqual(len(seen),2 if mode in ('grounded','auto') else 3)
        if mode == 'auto':
            audit = self.router.evidence.audit(self.chat['id'], self.run['answer_id'])
            self.assertEqual(audit['level'], 'auto')
            self.assertTrue(audit['answer_current'])
            self.assertEqual(audit['sources'][0]['kind'], 'local_document')
        self.assertTrue(all(q==('gpt-6.1-sol','xhigh',128000) for q in quality))


if __name__=='__main__':unittest.main()
