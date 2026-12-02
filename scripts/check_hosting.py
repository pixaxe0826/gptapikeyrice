"""Real container HTTP QA; disposable CI account, no provider API requests."""
import http.cookiejar
import json
from pathlib import Path
import sys
import time
from urllib import request,error

origin='http://127.0.0.1:3000'
jar=http.cookiejar.CookieJar();client=request.build_opener(request.ProxyHandler({}),request.HTTPCookieProcessor(jar))
def call(path,body=None):
    req=request.Request(origin+path,data=json.dumps(body).encode() if body is not None else None,
        headers={'Origin':origin,'X-GPT-Request':'1','Content-Type':'application/json'})
    with client.open(req,timeout=15) as response:return json.load(response)
for _ in range(60):
    try:call('/health');break
    except OSError:time.sleep(1)
else:raise SystemExit('Server did not start')
try:call('/api/runtime');raise AssertionError('Anonymous API access')
except error.HTTPError as exc:assert exc.code==401
call('/api/auth/login',{'password':'Disposable-container-qa-password'})
runtime=call('/api/runtime');assert runtime['platform']=='linux' and runtime['login_required']
project=call('/api/projects',{'name':'HTTP Container QA'})['project'];pid=project['id']
call('/api/files/write',{'project_id':pid,'path':'index.html','content':'<title>Container QA</title><button onclick="this.textContent=\'OK\'">Check</button>','expected_hash':None})
call('/api/files/write',{'project_id':pid,'path':'asset.js','content':'ASSET_OK','expected_hash':None})
preview=call('/api/preview',{'project_id':pid,'path':'index.html'})
assert preview['public_url'].startswith('http://127.0.0.1:3001/')
with client.open(preview['public_url'],timeout=15) as response:assert b'Container QA' in response.read()
with client.open('http://127.0.0.1:3001/asset.js',timeout=15) as response:assert b'ASSET_OK' in response.read()
# Main HTTP credentials never authorize the preview gateway, and gateway paths cannot expose app APIs.
try:client.open('http://127.0.0.1:3001/api/runtime',timeout=15);raise AssertionError('Preview exposed app API')
except error.HTTPError as exc:assert exc.code==404
command=call('/api/commands/start',{'project_id':pid,'argv':['node','--version']});assert command['exit_code']==0 and command['stdout'].startswith('v22.')
command=call('/api/commands/start',{'project_id':pid,'argv':['git','--version']});assert command['exit_code']==0
page=call('/api/browser',{'project_id':pid,'tool':'browser_open','arguments':{'url':preview['url']}});assert page['title']=='Container QA'
page=call('/api/browser',{'project_id':pid,'tool':'browser_click','arguments':{'selector':'button'}});assert 'OK' in page['text']
proof=dict(result='PASS',http_login=True,anonymous_denied=True,files=True,remote_preview=True,preview_app_origin_isolation=True,
           node22=True,git=True,browser_open_click=True,real_provider_requests=0)
Path('release-out').mkdir(exist_ok=True);Path('release-out/hosting.json').write_text(json.dumps(proof,indent=2))
print(json.dumps(proof))
