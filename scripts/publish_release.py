"""Publish only the four verified native artifacts and public CI evidence."""
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import zipfile

version=os.environ['RELEASE_VERSION'];commit=os.environ['BUILD_COMMIT'];run=os.environ['BUILD_RUN']
assert re.fullmatch(r'v\d+\.\d+\.\d+(?:-[A-Za-z0-9.]+)?',version)
assert re.fullmatch('[0-9a-f]{40}',commit) and run.isdigit()
destination=Path('publish-out');destination.mkdir(exist_ok=True);assets=[];evidence={}
for job,system,arch,extension in [('windows-2022','windows','x64','exe'),('macos-15','macos','arm64','zip'),
                                 ('macos-15-intel','macos','x64','zip'),('ubuntu-22.04','linux','x64','tar.gz')]:
    directory=Path('artifacts')/('native-'+job)
    build=json.loads((directory/'build.json').read_text());assert build['commit']==commit and build['version']==version
    for filename in ('smoke.json','launcher.json'):
        result=json.loads((directory/filename).read_text());assert result['result']=='PASS'
        evidence[job+'/'+filename]=result
    evidence[job+'/build.json']=build
    filename=f'GPTLocal-{version}-{system}-{arch}.{extension}'
    source=directory/filename;assert source.is_file() and source.stat().st_size>1000000
    target=destination/filename;shutil.copyfile(source,target);assets.append(target)
hosting=json.loads(Path('artifacts/hosting-linux/hosting.json').read_text());assert hosting['result']=='PASS'
evidence['hosting-linux/hosting.json']=hosting
evidence['verification.json']={'result':'PASS','commit':commit,'build_run':run,'build_url':f'https://github.com/pixaxe0826/gptapikeyrice/actions/runs/{run}',
                             'real_provider_requests':0,'device_user_acceptance':'NOT VERIFIED','developer_id_notarization':'NOT RUN'}
proof=destination/'verification.zip'
with zipfile.ZipFile(proof,'w',zipfile.ZIP_DEFLATED) as archive:
    for name,value in evidence.items():archive.writestr(name,json.dumps(value,indent=2))
assets.append(proof)
hashfile=destination/'SHA256SUMS.txt'
hashfile.write_text(''.join(hashlib.file_digest(p.open('rb'),'sha256').hexdigest()+'  '+p.name+'\n' for p in assets))
assets.append(hashfile)
notes=destination/'release-notes.md'
notes.write_text(f'''Windows · macOS · Linux용 첫 네이티브 배포입니다.

| 환경 | 파일 |
| --- | --- |
| Windows x64 | windows-x64.exe |
| Mac Apple Silicon | macos-arm64.zip |
| Mac Intel | macos-x64.zip |
| Linux x64 | linux-x64.tar.gz |

앱을 실행하면 기본 브라우저가 열립니다. Windows는 콘솔 없이 실행합니다. 앱 자체에 Python은 필요하지 않으며 프로젝트용 Python·Node·Git·Chromium은 별도 도구입니다. [Linux 서버 Docker Compose 설치](https://github.com/pixaxe0826/gptapikeyrice/blob/{commit}/deploy/README.md)에는 이 도구들이 포함됩니다.

API 키는 Windows DPAPI, macOS Keychain, Linux AES-256-GCM 계정 전용 저장소에 보관합니다. 기존 Windows 소스 설치의 data 디렉터리는 유지하며, 배포본의 --data-dir로 기존 위치를 선택할 수 있습니다. 키·대화·개인 로그는 배포물에 포함하지 않습니다.

정확한 소스 {commit}을 각 OS에서 빌드하고 네이티브 실행으로 키 저장/읽기/수정/삭제, 파일·외부 Python 명령, HTTP, 브라우저 클릭·스크린샷, 중복 실행과 종료를 확인했습니다. Docker 서버의 로그인·원격 미리보기·Node·Git도 실제 실행했습니다. [빌드와 검사](https://github.com/pixaxe0826/gptapikeyrice/actions/runs/{run}) 및 verification.zip에서 근거를 확인할 수 있습니다. 실제 OpenAI API 요청은 0회이며 사용자 기기 인수 검증은 별도입니다.

Windows 개발자 인증서 서명과 Mac Developer ID 서명·Apple 공증은 포함하지 않습니다. Mac 앱은 ad-hoc 서명 검사를 통과했으며 최초 실행 시 시스템 설정 → 개인정보 보호 및 보안에서 허용이 필요할 수 있습니다. Mac은 macOS 15, Linux는 Ubuntu 22.04 x64에서 검사했습니다.

SHA256SUMS.txt는 다운로드 파일의 체크섬입니다. 소스는 아래 GitHub 기본 압축 파일 또는 저장소에서 받을 수 있습니다.
''',encoding='utf-8')
subprocess.run(['gh','release','create',version,*map(str,assets),'--target',commit,'--title','GPT Local '+version+' — Windows / macOS / Linux','--notes-file',str(notes)],check=True)
