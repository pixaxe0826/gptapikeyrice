"""Packaged executable QA with isolated state, native secrets and no paid requests."""
import hashlib
import json
import os
from pathlib import Path
import sys
import threading
from urllib import request
def smoke(directory,result_path,keychain_path=None):
    import app
    from agent.preview import packages
    packages()
    import openai,pypdf,playwright.sync_api,psutil,cryptography,certifi
    from runtime_paths import coding_python,tls_context,resource_root,shell_prefix
    server=app.ChatServer(0,directory);server.agent.router.organizer.set_enabled(False)
    store=app.SecretStore(directory,'smoke-key.dpapi',keychain_path=keychain_path)
    key='sk-DISPOSABLE-PACKAGED-SMOKE-KEY'
    store.save(key);assert store.load()==key
    assert key.encode() not in store.path.read_bytes()
    store.save(key+'-UPDATED');assert store.load()==key+'-UPDATED';store.delete();assert not store.path.exists()
    project=server.agent.router.projects.create('Packaged QA')
    from pypdf import PdfWriter
    from integrations.hallucheck.documents import _parse_pdf_portable
    writer=PdfWriter();writer.add_blank_page(width=200,height=200);writer.write(directory/'sample.pdf')
    assert _parse_pdf_portable(directory/'sample.pdf').total_pages==1
    files=server.agent.router.files;saved=files.write(project['id'],'check.py','print("PACKAGED_OK")\n')
    assert files.read(project['id'],'check.py')['content_hash']==saved['content_hash']
    python=coding_python();executed=False
    if python:
        command=server.agent.router.processes.start(project['id'],'smoke',[python,'check.py'],wait_seconds=30)
        assert command['exit_code']==0 and 'PACKAGED_OK' in command['stdout'];executed=True
    files.write(project['id'],'index.html','<title>Packaged QA</title><button onclick="this.textContent=\'CLICKED\'">CHECK</button>')
    preview=server.agent.router.previews.open(project['id'])
    browser=server.agent.router.browser
    page=browser.call('browser_open',{'url':preview['url']},project['id'])
    assert page['title']=='Packaged QA'
    page=browser.call('browser_click',{'selector':'button'},project['id'])
    assert 'CLICKED' in page['text']
    shot=browser.call('browser_screenshot',{},project['id']);assert shot['artifact_id']
    assert (resource_root()/'static/index.html').is_file();assert tls_context().cert_store_stats()['x509_ca']>0
    thread=threading.Thread(target=server.serve_forever,daemon=True);thread.start()
    try:
        opener=request.build_opener(request.ProxyHandler({}))
        with opener.open(server.origin+'/api/runtime',timeout=5) as r:runtime=json.load(r)
        assert runtime['platform']==sys.platform and runtime['shell_prefix']==shell_prefix()
        with opener.open(server.origin+'/',timeout=5) as r:assert b'GPT Local' in r.read()
        with opener.open(server.origin+'/static/chat-actions.js',timeout=5) as r:assert b'chat-context-menu' in r.read()
    finally:server.shutdown();server.server_close();thread.join(3)
    proof=dict(result='PASS',platform=sys.platform,architecture=__import__('platform').machine(),
        frozen=bool(getattr(sys,'frozen',False)),native_key_save_load_update_delete=True,secret_not_plaintext=True,
        files=True,external_python_execution=executed,http=True,static_assets=True,tls_ca_bundle=True,
        optional_dependencies=True,browser_open_click_screenshot=True,real_provider_requests=0)
    if result_path:result_path.parent.mkdir(parents=True,exist_ok=True);result_path.write_text(json.dumps(proof,indent=2),encoding='utf-8')
    return proof
