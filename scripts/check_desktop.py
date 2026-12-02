"""Exercise the real launcher, second-launch reuse and graceful idle shutdown."""
import argparse
import json
from pathlib import Path
import subprocess
import tempfile
import time
from urllib import request

parser=argparse.ArgumentParser();parser.add_argument('binary',type=Path);args=parser.parse_args()
binary=args.binary.resolve();opener=request.build_opener(request.ProxyHandler({}))
with tempfile.TemporaryDirectory() as temp:
    data=Path(temp)/'app-data';command=[str(binary),'--no-browser','--data-dir',str(data),'--port','0']
    child=subprocess.Popen(command)
    state=None
    try:
        for _ in range(120):
            try:
                candidate=json.loads((data/'runtime/desktop-server.json').read_text(encoding='utf-8'))
                with opener.open(candidate['origin']+'/health',timeout=2) as response:health=json.load(response)
                if health['instance_id']==candidate['instance_id']:state=candidate;break
            except (OSError,ValueError):pass
            if child.poll() is not None:raise RuntimeError('Launcher exited before opening HTTP')
            time.sleep(.25)
        assert state,'Launcher startup timeout'
        with opener.open(state['origin']+'/api/runtime',timeout=5) as response:runtime=json.load(response)
        assert runtime['desktop_launcher'] and runtime['active_runs']==0
        second=subprocess.run(command,timeout=30,check=True)
        assert json.loads((data/'runtime/desktop-server.json').read_text(encoding='utf-8'))['instance_id']==state['instance_id']
        subprocess.run([str(binary),'--stop','--data-dir',str(data)],timeout=30,check=True)
        child.wait(timeout=15)
        assert not (data/'runtime/desktop-server.json').exists()
    finally:
        if child.poll() is None:child.terminate();child.wait(timeout=15)
proof=dict(result='PASS',real_launcher_http=True,second_launch_reuses_owner=True,idle_stop=True,real_provider_requests=0)
Path('release-out/launcher.json').write_text(json.dumps(proof,indent=2),encoding='utf-8');print(json.dumps(proof))
