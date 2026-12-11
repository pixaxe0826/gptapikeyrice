"""Run the real ACP entry point with a scripted editor and disposable model."""
from contextlib import ExitStack
import json
from pathlib import Path
from queue import Queue
import subprocess
import sys
from tempfile import TemporaryDirectory
import threading
import unittest

from agent.policy import Policy


MODEL_FIXTURE = '''
import json, sys, time
from uuid import uuid4
from types import SimpleNamespace
from agent.runner import RunManager
from agent.transport import Cancelled
import app
original = RunManager.__init__
def init(self, *args, **kwargs):
    original(self, *args, **kwargs)
    received = {}
    def generate(history, config, tools, instructions, on_delta, cancelled, *unused, **kwargs):
        if config['prompt'] == 'cancel':
            while not cancelled():
                time.sleep(.02)
            raise Cancelled()
        prompt = config['source_message_id']
        step = received.get(prompt, 0)
        received[prompt] = step + 1
        calls = [
            ('update_plan', {'steps':[{'title':'Inspect file','status':'in_progress'}]}),
            ('read_file', {'path':'example.txt','offset':1,'limit':10}),
            ('run_command', {'argv':[sys.executable,'-c','print(42)'],'cwd':'.','timeout_seconds':5,'background':False}),
        ]
        text = ''
        if step < len(calls):
            name, args = calls[step]
            call = {'type':'function_call','call_id':'call-'+str(uuid4()),'name':name,'arguments':json.dumps(args)}
            items = [call]
        else:
            text = 'Done.'
            on_delta(text)
            items = []
        return {'id':str(uuid4()), 'items':items, 'calls':items, 'text':text,
                'usage':{'input_tokens':8,'output_tokens':2,'total_tokens':10}}
    self.transport = SimpleNamespace(generate=generate)
RunManager.__init__ = init
sys.argv = ['app.py','acp',*sys.argv[1:]]
raise SystemExit(app.main())
'''


class ACPTests(unittest.TestCase):
    def editor(self, root, capabilities):
        cleanup = self.enterContext(ExitStack())
        data = root/'data'
        Policy(data).save([{'tool':'run_command','decision':'ask'}])
        child = subprocess.Popen([sys.executable,'-c',MODEL_FIXTURE,'--data-dir',str(data)],
                                 stdin=subprocess.PIPE,stdout=subprocess.PIPE,stderr=subprocess.PIPE,
                                 text=True, cwd=Path(__file__).resolve().parents[1])
        cleanup.callback(child.stderr.close)
        cleanup.callback(child.stdout.close)
        cleanup.callback(child.stdin.close)
        def stop():
            if child.poll() is None:
                child.stdin.close()
                try:
                    child.wait(timeout=6)
                except subprocess.TimeoutExpired:
                    child.kill()
                    child.wait()
        cleanup.callback(stop)
        reader = Queue()
        threading.Thread(target=lambda: [reader.put(line) for line in child.stdout],daemon=True).start()
        def send(**fields):
            child.stdin.write(json.dumps(dict(jsonrpc='2.0', **fields))+'\n')
            child.stdin.flush()
        def receive():
            return json.loads(reader.get(timeout=12))
        send(id=1,method='initialize',params={'protocolVersion':1,'clientCapabilities':capabilities})
        self.assertEqual(receive()['result']['protocolVersion'],1)
        send(id=2,method='authenticate',params={'methodId':'local'})
        self.assertEqual(receive()['result'],{})
        directory = root/'project'
        directory.mkdir()
        (directory/'example.txt').write_text('disk\n')
        send(id=3,method='session/new',params={'cwd':str(directory),'mcpServers':[]})
        session_id = receive()['result']['sessionId']
        return send, receive, session_id, directory

    def test_updates_permission_and_capability_gated_terminal_and_file_requests(self):
        directory = Path(self.enterContext(TemporaryDirectory()))
        send, receive, session_id, workspace = self.editor(directory,{'fs':{'readTextFile':True},'terminal':True})
        send(id=4,method='session/prompt',params={'sessionId':session_id,'prompt':[{'type':'text','text':'Check it'}]})
        methods, updates = [], []
        while True:
            message = receive()
            if message.get('id') == 4:
                self.assertEqual(message['result']['stopReason'],'end_turn')
                break
            method = message['method']
            if method == 'session/update':
                updates.append(message['params']['update']['sessionUpdate'])
                continue
            methods.append(method)
            if method == 'session/request_permission':
                reply = {'outcome':{'outcome':'selected','optionId':'allow-once'}}
            elif method == 'fs/read_text_file':
                self.assertEqual(Path(message['params']['path']),(workspace/'example.txt').resolve())
                reply = {'content':'unsaved editor buffer\n'}
            else:
                reply = {'terminal/create':{'terminalId':'fixture'},
                         'terminal/wait_for_exit':{'exitCode':0},'terminal/output':{'output':'42\n'},
                         'terminal/release':{}}[method]
            send(id=message['id'],result=reply)
        self.assertEqual(methods,['fs/read_text_file','session/request_permission','terminal/create',
                                  'terminal/wait_for_exit','terminal/output','terminal/release'])
        self.assertTrue({'agent_message_chunk','tool_call','tool_call_update','plan','usage_update'} <= set(updates))
        self.assertEqual((workspace/'example.txt').read_text(),'disk\n')
        send(id=5,method='session/prompt',params={'sessionId':session_id,'prompt':[{'type':'text','text':'cancel'}]})
        send(method='session/cancel',params={'sessionId':session_id})
        while (message:=receive()).get('id') != 5:
            pass
        self.assertEqual(message['result']['stopReason'],'cancelled')

    def test_missing_capabilities_use_local_tools(self):
        directory = Path(self.enterContext(TemporaryDirectory()))
        send, receive, session_id, _ = self.editor(directory,{})
        send(id=4,method='session/prompt',params={'sessionId':session_id,'prompt':[{'type':'text','text':'Run locally'}]})
        while True:
            message = receive()
            if message.get('id') == 4:
                self.assertEqual(message['result']['stopReason'],'end_turn')
                break
            if message.get('method') != 'session/update':
                self.assertEqual(message.get('method'),'session/request_permission')
                send(id=message['id'],result={'outcome':{'outcome':'selected','optionId':'allow-once'}})
