"""Build only explicit application resources; never include runtime user data."""
import argparse
import importlib.metadata as metadata
import json
from pathlib import Path
import platform
import shutil
import subprocess
import sys
import zipfile

ROOT=Path(__file__).resolve().parents[1]
def main():
    parser=argparse.ArgumentParser();parser.add_argument('--version',required=True);args=parser.parse_args()
    target=ROOT/'release-out';target.mkdir(exist_ok=True)
    notices=ROOT/'build/THIRD_PARTY_LICENSES';notices.mkdir(parents=True,exist_ok=True)
    distributions=[]
    for dist in metadata.distributions():
        name=dist.metadata['Name']
        if name.lower() in ('pymupdf','pip','setuptools','pyinstaller-hooks-contrib'):continue
        distributions.append({'name':name,'version':dist.version,'license':str(dist.metadata.get('License-Expression') or dist.metadata.get('License') or ''),'project_url':str(dist.metadata.get('Home-page') or '')})
        for file in dist.files or []:
            if '.dist-info/' in str(file) and any(k in file.name.lower() for k in ('license','copying','notice')):
                destination=notices/name/str(file).split('.dist-info/',1)[1];destination.parent.mkdir(parents=True,exist_ok=True)
                shutil.copyfile(dist.locate_file(file),destination)
    (notices/'DEPENDENCIES.json').write_text(json.dumps(distributions,indent=2),encoding='utf-8')
    import sysconfig
    for filename in ('LICENSE.txt','LICENSE'):
        for directory in (Path(sys.base_prefix),Path(sysconfig.get_path('stdlib'))):
            file=directory/filename
            if file.is_file():shutil.copyfile(file,notices/'PYTHON-LICENSE.txt');break
    command=[sys.executable,'-m','PyInstaller','--noconfirm','--clean','--name','GPTLocal','--noupx',
             '--add-data',str(ROOT/'static')+':static','--add-data',str(notices)+':THIRD_PARTY_LICENSES',
             '--add-data',str(ROOT/'THIRD_PARTY_NOTICES.md')+':.',
             '--exclude-module','pymupdf','--exclude-module','fitz','--exclude-module','tkinter']
    for module in ('openai','pypdf','playwright','psutil','cryptography','certifi','mcp_types'):
        command+=['--collect-all',module]
    ruff=Path(sysconfig.get_path('scripts'))/('ruff.exe' if sys.platform=='win32' else 'ruff')
    if not ruff.is_file():
        raise RuntimeError('Install requirements.txt in the build environment to bundle Ruff.')
    command+=['--add-binary',str(ruff)+':bin']
    # MCP's optional server CLI exits when its extras are absent. Collect client data/metadata without importing it.
    command+=['--collect-data','mcp','--copy-metadata','mcp','--exclude-module','mcp.cli']
    # SDK 2.x and 3.x have different HTTP client dependencies. Collect the installed one.
    for module in ('httpx','httpx2'):
        if __import__('importlib.util',fromlist=['find_spec']).find_spec(module):command+=['--collect-all',module]
    if sys.platform=='win32':command+=['--onefile','--windowed']
    elif sys.platform=='darwin':
        # PyInstaller's default ad-hoc signing avoids enabling library validation without a Team ID.
        command+=['--onedir','--windowed','--osx-bundle-identifier','com.pixaxe0826.gptapikeyrice']
    else:command+=['--onedir']
    subprocess.run(command+[str(ROOT/'desktop.py')],cwd=ROOT,check=True)
    system={'win32':'windows','darwin':'macos'}.get(sys.platform,'linux');arch={'AMD64':'x64','x86_64':'x64','arm64':'arm64','aarch64':'arm64'}.get(platform.machine(),platform.machine())
    stem=f'GPTLocal-{args.version}-{system}-{arch}'
    if sys.platform=='win32':shutil.copyfile(ROOT/'dist/GPTLocal.exe',target/(stem+'.exe'))
    elif sys.platform=='darwin':subprocess.run(['ditto','-c','-k','--sequesterRsrc','--keepParent',str(ROOT/'dist/GPTLocal.app'),str(target/(stem+'.zip'))],check=True)
    else:
        import tarfile
        with tarfile.open(target/(stem+'.tar.gz'),'w:gz') as archive:archive.add(ROOT/'dist/GPTLocal',arcname='GPTLocal')
    commit=subprocess.check_output(['git','rev-parse','HEAD'],cwd=ROOT,text=True).strip()
    (target/'build.json').write_text(json.dumps(dict(version=args.version,commit=commit,platform=sys.platform,architecture=platform.machine(),python=sys.version),indent=2),encoding='utf-8')
if __name__=='__main__':main()
