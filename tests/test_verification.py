"""Offline verification contracts; real files and fake SDK, no provider requests."""
import json
import os
from pathlib import Path
import sys
import tempfile
import threading
import time
from types import SimpleNamespace as NS
import unittest
from unittest.mock import patch
from uuid import uuid4
import zipfile

sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
import app
from agent.verification import Verification,ProjectPermissions,BoundedResolver,TERMINAL
from provider import APIError

QUOTE='외부 반출 시 보안 담당자의 사전 승인을 받아야 한다.'
PARAPHRASE='외부에 자료를 전달하려면 보안 담당자가 먼저 허락해야 합니다 (근거: guide.md, 1행).'


class FakeSDK:
    def __init__(self,tier='sol',quote=QUOTE,sources=True,bad_span=False,fail=False,usage=True,hold=False):
        self.responses=self;self.calls=[];self.tier=tier;self.quote=quote;self.sources=sources
        self.bad_span=bad_span;self.fail=fail;self.usage=usage
        self.entered=threading.Event();self.release=threading.Event()
        if not hold:self.release.set()
    def close(self):self.release.set()
    def create(self,**kw):
        self.calls.append(kw);self.entered.set()
        if not self.release.wait(5):raise RuntimeError('test timeout')
        if self.fail:raise RuntimeError('upstream error with sk-'+('x'*25))
        name=kw.get('text',{}).get('format',{}).get('name','search')
        if name=='model_route':data={'tier':self.tier,'reason':'다중 조건 검증'}
        elif name=='claims':data={'claims':[{'claim':'이 제품은 2026년에 출시됐다.','span':'없는 원문' if self.bad_span else kw['input']}]}
        elif name=='local_verdict':
            data={'verdict':'matched','confidence':.95,'explanation':'승인 조건 일치','evidence_quote':self.quote,'diff_note':None}
        elif name=='verdict':
            data={'verdict':'supported','confidence':.9,'explanation':'공식 출처 확인','correction':None,'used_sources':[1]}
        else:data=None
        if data is None:
            result='출시일은 2026년이다.'
            annotations=[NS(type='url_citation',url='https://example.com/official',title='공식 출처',start_index=0)] if self.sources else []
            output=[NS(type='message',content=[NS(type='output_text',text=result,annotations=annotations)])]
        else:result=json.dumps(data,ensure_ascii=False);output=[]
        return NS(id='resp_'+str(uuid4()),model=kw['model'],status='completed',output_text=result,output=output,
                  usage=NS(input_tokens=10,output_tokens=5,total_tokens=15) if self.usage else None)


class VerificationTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory(dir=os.environ.get('GPT_TEST_TMP'))
        self.server=app.ChatServer(0,Path(self.temp.name)/'data')
        self.router=self.server.agent.router;self.verifier=self.router.verification
        self.project=self.router.projects.create('citations');self.root=Path(self.project['root'])
        (self.root/'guide.md').write_text(QUOTE+'\n연간 예산은 3,500만 원이다.\n',encoding='utf-8')
        self.original_settings=self.server.settings.load()
        self.sdk=FakeSDK();self.verifier.sdk_factory=lambda job:self.sdk
    def tearDown(self):
        self.sdk.release.set();self.server.server_close();self.temp.cleanup()
    def start(self,text=PARAPHRASE,mode='local',**extra):
        return self.verifier.start(dict(text=text,project_id=self.project['id'],mode=mode,allow_api=mode!='local',**extra))
    def done(self,job):
        end=time.monotonic()+5
        while time.monotonic()<end:
            value=self.verifier.get(job['id'])
            if value['status'] in TERMINAL:return value
            time.sleep(.02)
        self.fail('job did not settle')

    def test_offline_matched_conflict_missing_and_usage_zero(self):
        text='\n'.join(['"'+QUOTE+'" (근거: guide.md, 1행).',
            '연간 예산은 3,200만 원이다 (근거: guide.md, 2행).',
            '출시일은 2026년이다 (근거: missing.txt, 1행).'])
        job=self.done(self.start(text))
        self.assertEqual(job['status'],'completed',job['error'])
        verdicts=[item['verdict'] for item in job['result']['items']]
        self.assertIn('matched',verdicts);self.assertIn('conflict',verdicts);self.assertIn('file_not_found',verdicts)
        self.assertEqual(self.sdk.calls,[]);self.assertEqual(job['requests'],[])
        self.assertEqual(self.server.usage.summary()['requests'],0)
        self.assertEqual(self.server.settings.load(),self.original_settings)
        self.assertTrue((self.verifier.directory/job['id']/'report.html').is_file())

    def test_semantic_router_and_global_usage_are_preserved(self):
        job=self.done(self.start(mode='local_ai'))
        self.assertEqual(job['status'],'completed',job['error'])
        self.assertEqual([call['model'] for call in self.sdk.calls],['gpt-6.1-terra','gpt-6.1-sol'])
        item=job['result']['items'][0]
        self.assertEqual(item['method'],'llm_verified');self.assertEqual(item['routed_model'],'gpt-6.1-sol')
        self.assertEqual(item['matched_quote'],QUOTE)
        self.assertEqual(job['usage']['total_tokens'],30)
        self.assertEqual(self.server.usage.summary()['total_tokens'],30)
        self.assertEqual(self.server.settings.load(),self.original_settings)

    def test_fabricated_quote_cannot_pass_as_verified(self):
        self.sdk.quote='문서에 없는 가짜 인용문'
        job=self.done(self.start(mode='local_ai'));item=job['result']['items'][0]
        self.assertEqual(item['verdict'],'file_uncertain');self.assertEqual(item['method'],'llm_unverified')
        self.assertEqual(item['confidence'],0)

    def test_workspace_boundary_and_secret_names_apply_to_filename_search(self):
        (self.root/'auth.json').write_text('PRIVATE_AUTH',encoding='utf-8')
        (self.root/'private.dpapi').write_text('PRIVATE_DPAPI',encoding='utf-8')
        permissions=ProjectPermissions(self.router.files,self.project);resolver=BoundedResolver(permissions)
        self.assertNotIn('auth.json',[p.name for p in resolver._ensure_index()])
        for ref in ('auth.json','private.dpapi','../../outside.txt',str(Path(self.temp.name)/'outside.txt'),
                    r'\\untrusted.invalid\share\report.md'):
            self.assertEqual(resolver.resolve(ref).status,'denied',ref)
        self.assertNotIn('PRIVATE_',json.dumps(self.done(self.start('内容 (근거: auth.json, 1행).')),ensure_ascii=False))

    def test_pdf_docx_hwpx_are_read_without_sdk(self):
        import pymupdf
        doc=pymupdf.open();page=doc.new_page();page.insert_text((50,50),'BUDGET 3500')
        doc.save(self.root/'sample.pdf');doc.close()
        with zipfile.ZipFile(self.root/'sample.docx','w') as z:
            z.writestr('word/document.xml','<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"><w:body><w:p><w:r><w:t>BUDGET 3500</w:t></w:r></w:p></w:body></w:document>')
        with zipfile.ZipFile(self.root/'sample.hwpx','w') as z:
            z.writestr('Contents/section0.xml','<hp:sec xmlns:hp="http://www.owpml.org/owpml/2021/paragraph"><hp:p><hp:run><hp:t>BUDGET 3500</hp:t></hp:run></hp:p></hp:sec>')
        from integrations.hallucheck.documents import load_document
        for name in ('sample.pdf','sample.docx','sample.hwpx'):
            document=load_document(self.root/name)
            self.assertIn('BUDGET 3500',document.full_text,name)
        self.assertEqual(self.sdk.calls,[])

    def test_cloud_office_document_is_not_opened_for_zip_preflight(self):
        (self.root/'cloud.docx').write_bytes(b'ONLINE_ONLY_PLACEHOLDER')
        resolver=BoundedResolver(ProjectPermissions(self.router.files,self.project))
        with patch('integrations.hallucheck.resolver.is_cloud_only_file',return_value=True),\
             patch('agent.verification.zipfile.ZipFile',side_effect=AssertionError('must not hydrate cloud file')):
            self.assertEqual(resolver.resolve('cloud.docx').status,'cloud_only')

    def test_source_origin_stays_with_answer_and_detects_edits(self):
        chat={'id':str(uuid4()),'title':'citation test','revision':0,'model':'gpt-6.1-sol','messages':[
            {'id':str(uuid4()),'role':'assistant','content':PARAPHRASE,'status':'complete'}]}
        chat,_=self.server.vault.save(chat);answer=chat['messages'][0]['id']
        run,_=self.server.agent.store.create(chat['id'],answer,str(uuid4()),{'model':'gpt-6.1-sol'},[],self.project['id'])
        self.server.agent.store.transition(run['id'],'completed')
        another=self.router.projects.create('later selection');self.router.projects.for_chat(another['id'],chat['id'])
        job=self.done(self.verifier.start({'chat_id':chat['id'],'message_id':answer,'mode':'local'}))
        self.assertEqual(job['project_id'],self.project['id']);self.assertTrue(job['source_current'])
        (self.root/'guide.md').write_text(QUOTE+' UPDATED',encoding='utf-8')
        self.assertFalse(self.verifier.get(job['id'])['source_current'])
        chat['messages'][0]['content']='changed';self.server.vault.save(chat)
        self.assertFalse(self.verifier.get(job['id'])['source_current'])

    def test_dedup_cancel_and_no_judge_after_cancel(self):
        self.sdk.release.clear()
        job=self.start(mode='local_ai');self.assertTrue(self.sdk.entered.wait(2))
        duplicate=self.start(mode='local_ai');self.assertEqual(job['id'],duplicate['id'])
        fast=self.done(self.start('"'+QUOTE+'" (근거: guide.md, 1행).'))
        self.assertEqual(fast['status'],'completed')
        self.verifier.cancel(job['id']);self.sdk.release.set()
        self.assertEqual(self.done(job)['status'],'cancelled')
        self.assertEqual(len(self.sdk.calls),1)
        self.assertEqual(self.server.usage.summary()['total_tokens'],15)

    def test_recovery_never_replays_api(self):
        self.verifier.close()
        with self.verifier.store.connect() as db:
            db.execute("""INSERT INTO verification_jobs VALUES(
                'old',NULL,NULL,NULL,'web','running','hash','old','{}','running',NULL,'','stamp','stamp')""")
        recovered=Verification(self.router);self.router.verification=recovered;self.verifier=recovered
        recovered.sdk_factory=lambda job:self.fail('must not replay')
        self.assertEqual(recovered.get('old')['status'],'recovery_required')

    def test_web_four_calls_and_missing_evidence_is_not_supported(self):
        job=self.done(self.start('이 제품은 2026년에 출시됐다.',mode='web'))
        self.assertEqual(job['status'],'completed',job['error'])
        self.assertEqual(len(self.sdk.calls),4)
        self.assertEqual(job['result']['results'][0]['verdict']['verdict'],'supported')
        self.assertEqual(job['usage']['total_tokens'],60)
        self.sdk.sources=False;self.sdk.calls.clear()
        second=self.done(self.start('이 제품은 2027년에 출시됐다.',mode='web'))
        self.assertEqual(second['result']['results'][0]['verdict']['verdict'],'insufficient')
        self.assertEqual(len(self.sdk.calls),2)

    def test_invalid_extraction_and_unknown_usage_are_honest(self):
        self.sdk.bad_span=True
        job=self.done(self.start('출시일은 2026년이다.',mode='web'))
        self.assertEqual(job['status'],'failed')
        self.sdk.bad_span=False;self.sdk.usage=False
        job=self.done(self.start(mode='local_ai'))
        self.assertEqual(job['unknown_requests'],2)
        self.assertEqual(self.server.usage.summary()['requests'],1) # extraction only, known receipt
        self.assertEqual(self.server.settings.load(),self.original_settings)

    def test_cost_and_internet_gates(self):
        with self.assertRaises(APIError):
            self.verifier.start({'mode':'web','text':'a'})
        self.router.projects.configure(self.project['id'],{'internet':False})
        with self.assertRaises(APIError):self.start('fact',mode='web')
        with self.assertRaises(APIError):self.verifier.configure({'max_claims':100})
        self.verifier.configure({'sol_model':'gpt-6.1-sol','reasoning_effort':'high'})
        self.assertEqual(self.server.settings.load(),self.original_settings)

    def test_real_sdk_client_uses_sdk_transport_without_network(self):
        with patch.object(self.server.store,'load',return_value='sk-DISPOSABLE-NO-REQUEST'):
            client=self.verifier.make_client({})
        try:
            self.assertFalse(client._client.trust_env)
            self.assertFalse(client._client.follow_redirects)
            self.assertEqual(client.max_retries,0)
            self.assertEqual(str(client.base_url),'https://api.openai.com/v1/')
        finally:client.close()

    def test_client_initialization_failure_is_not_document_error_and_no_secrets_logged(self):
        def fail(job):raise ModuleNotFoundError('private-message sk-'+('x'*30))
        self.verifier.sdk_factory=fail
        job=self.done(self.start(mode='local_ai'))
        self.assertEqual(job['status'],'failed')
        self.assertIn('클라이언트',job['error']);self.assertNotIn('문서 형식',job['error'])
        self.assertEqual(job['requests'],[])
        self.assertEqual(job['diagnostic']['phase'],'client_initialization')
        self.assertEqual(job['diagnostic']['exception_type'],'ModuleNotFoundError')
        self.assertNotIn('private-message',json.dumps(job))
        self.assertNotIn('sk-'+('x'*30),json.dumps(job))
        self.assertTrue(job['diagnostic']['frames'])

    def test_sdk_factory_closes_http_client_when_openai_initialization_fails(self):
        http=NS(close=lambda:closed.append(True));closed=[]
        def fail(**kwargs):raise RuntimeError('constructor failed')
        fake=NS(OpenAI=fail,DefaultHttpxClient=lambda **kwargs:http)
        with patch.dict(sys.modules,{'openai':fake}),patch.object(self.server.store,'load',return_value='sk-DISPOSABLE-NO-REQUEST'):
            with self.assertRaises(RuntimeError):self.verifier.make_client({})
        self.assertEqual(closed,[True])

    def test_invalid_model_json_is_response_error_with_preserved_usage(self):
        original=self.sdk.create
        def malformed(**kwargs):
            response=original(**kwargs);response.output_text='not json';return response
        self.sdk.create=malformed
        job=self.done(self.start('출시일은 2026년이다.',mode='web'))
        self.assertEqual(job['status'],'failed');self.assertIn('웹 검증 응답',job['error'])
        self.assertEqual(job['usage']['total_tokens'],15)
        self.assertEqual(job['diagnostic']['exception_type'],'JSONDecodeError')


if __name__=='__main__':unittest.main()
