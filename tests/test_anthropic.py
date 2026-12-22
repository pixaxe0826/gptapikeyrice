import io
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import time
import unittest
from unittest.mock import patch
from urllib.error import HTTPError

from agent.anthropic import ClaudeModels, ClaudeTransport, cached_request, messages_for, profile, thinking_config
from agent.store import TERMINAL
from agent.transport import Cancelled
from app import ChatServer
from provider import APIError

MODEL='claude-sonnet-5-5'
MODEL_INFO={'id':MODEL,'max_tokens':32768,'capabilities':{
    'thinking':{'types':{'adaptive':{'supported':True},'enabled':{'supported':True}}},
    'effort':{'low':{'supported':True},'high':{'supported':True},'xhigh':{'supported':True}},
}}


def stream(blocks, stop='end_turn', response_id='msg_one'):
    events=[{'type':'message_start','message':{'id':response_id,'model':MODEL,
            'usage':{'input_tokens':12,'cache_read_input_tokens':8}}}]
    for i,block in enumerate(blocks):
        start=dict(block)
        deltas=[]
        for field,kind in [('text','text_delta'),('thinking','thinking_delta'),('signature','signature_delta')]:
            if field in start:
                deltas.append({'type':kind,field:start[field]})
                start[field]=''
        if block['type']=='tool_use':
            raw=json.dumps(start['input']);start['input']={}
            deltas.extend({'type':'input_json_delta','partial_json':part} for part in (raw[:4],raw[4:]))
        events.append({'type':'content_block_start','index':i,'content_block':start})
        events.extend({'type':'content_block_delta','index':i,'delta':delta} for delta in deltas)
        events.append({'type':'content_block_stop','index':i})
    events.extend([{'type':'message_delta','delta':{'stop_reason':stop},'usage':{'output_tokens':3}},
                   {'type':'message_stop'}])
    return io.BytesIO(''.join('data: '+json.dumps(event)+'\n\n' for event in events).encode())


def transport():
    return ClaudeTransport(SimpleNamespace(key=lambda:'sk-ant-mock-token',details=lambda _:MODEL_INFO))


def prefix_error(position='1.content.0', reason='The block is bound to a different conversation.'):
    message = f'messages.{position}: Invalid `signature` in `thinking` block. {reason} private-details'
    body = json.dumps({'error':{'type':'invalid_request_error','message':message}}).encode()
    return HTTPError('https://api.anthropic.com/v1/messages',400,'Bad Request',{},io.BytesIO(body))


class ClaudeTests(unittest.TestCase):
    def test_changed_tools_repair_only_rejected_thinking_suffix_once(self):
        def thought(signature):
            return {'type':'reasoning','anthropic_block':{
                'type':'thinking','thinking':'','signature':signature}}
        history = [
            {'role':'user','content':'Start'}, thought('valid'),
            {'role':'assistant','content':'First'}, {'role':'user','content':'Inspect'},
            thought('stale'), {'type':'function_call','call_id':'one','name':'read_file','arguments':'{}'},
            {'type':'function_call_output','call_id':'one','output':'result'},
            {'type':'reasoning','anthropic_block':{'type':'redacted_thinking','data':'opaque'}},
            {'role':'assistant','content':'Done'}, {'role':'user','content':'Check again'}]
        config = {'model':MODEL,'reasoning_effort':'high','max_output_tokens':2000}
        responses = [prefix_error('3.content.0'), stream([thought('new')['anthropic_block'],
                     {'type':'tool_use','id':'two','name':'fetch_url','input':{}}],'tool_use'),
                     stream([{'type':'text','text':'OK'}])]
        def generate():
            return transport().generate(history,config,[{'type':'function','name':'fetch_url','parameters':{}}],
                                        'Help',lambda _:None,lambda:False,lambda _:None)
        with patch('agent.anthropic.request.build_opener') as opener:
            send = opener.return_value.open
            send.side_effect = responses
            result = generate()
            history.extend(result['items'])
            history.append({'type':'function_call_output','call_id':'two','output':'200'})
            self.assertEqual(generate()['text'],'OK')
        first, retry, following = [json.loads(call.args[0].data) for call in send.call_args_list]
        self.assertEqual(first['messages'][3]['content'][0]['signature'],'stale')
        del first['messages'][3]['content'][0]
        del first['messages'][5]['content'][0]
        self.assertEqual(retry,first)
        self.assertEqual([b['signature'] for m in following['messages'] for b in m['content']
                          if b['type']=='thinking'],['valid','new'])

    def test_thinking_recovery_is_specific_bounded_and_does_not_commit_on_failure(self):
        history = [{'role':'user','content':'Ask'},
                   {'type':'reasoning','anthropic_block':{'type':'thinking','thinking':'','signature':'old'}},
                   {'role':'assistant','content':'Answer'}, {'role':'user','content':'Again'}]
        original = json.dumps(history)
        config = {'model':MODEL,'reasoning_effort':'high','max_output_tokens':2000}
        for failures in ([prefix_error(reason='Another error.')], [prefix_error('1.content.1')],
                         [prefix_error('99.content.0')], [prefix_error(),prefix_error()]):
            with patch('agent.anthropic.request.build_opener') as opener:
                send = opener.return_value.open
                send.side_effect = failures
                with self.assertRaises(APIError) as failure:
                    transport().generate(history,config,[],'Help',lambda _:None,lambda:False,lambda _:None)
                self.assertEqual(failure.exception.status,400)
                self.assertNotIn('private-details',failure.exception.message)
                self.assertEqual(send.call_count,len(failures))
                self.assertEqual(json.dumps(history),original)

    def test_thinking_retry_respects_cancellation_and_paused_server_tools(self):
        history = [{'role':'user','content':'Ask'},
                   {'type':'reasoning','anthropic_block':{'type':'thinking','thinking':'','signature':'old'}},
                   {'role':'assistant','content':'Answer'}, {'role':'user','content':'Again'}]
        config = {'model':MODEL,'reasoning_effort':'high','max_output_tokens':2000}
        with patch('agent.anthropic.request.build_opener') as opener:
            send = opener.return_value.open
            send.side_effect = [prefix_error()]
            cancelled = iter([False, True])
            with self.assertRaises(Cancelled):
                transport().generate(history,config,[],'Help',lambda _:None,lambda:next(cancelled),lambda _:None)
            self.assertEqual(send.call_count,1)
        with patch('agent.anthropic.request.build_opener') as opener:
            send = opener.return_value.open
            send.side_effect = [stream([{'type':'text','text':'Wait'}],'pause_turn'),prefix_error()]
            with self.assertRaises(APIError) as failure:
                transport().generate(history,config,[],'Help',lambda _:None,lambda:False,lambda _:None)
            self.assertEqual(send.call_count,2)
            self.assertEqual(len(failure.exception.additional_receipts),1)

    def test_same_chat_plan_act_plan_preserves_answers_and_refreshes_tools(self):
        with TemporaryDirectory() as temp:
            server = ChatServer(0, Path(temp))
            try:
                server.agent.router.organizer.set_enabled(False)
                server.claude.key = lambda:'sk-ant-disposable-unit'
                server.claude.details = lambda _:MODEL_INFO
                project = server.agent.router.projects.create('Mode switches')
                requests = []
                def reply(key, path, body, timeout):
                    requests.append(body)
                    n = len(requests)
                    return stream([{'type':'thinking','thinking':'','signature':f'signed-{n}'},
                                   {'type':'text','text':f'answer-{n}'}],response_id=f'msg_{n}')
                chat_id = None
                with patch('agent.anthropic.open_request',side_effect=reply):
                    for step, plan in enumerate((True,False,True,True),1):
                        run = server.agent.create_headless({
                            'project':project['id'],'model':MODEL,'prompt':f'question-{step}',
                            'reasoning_effort':'high','plan':plan},client_session=chat_id)
                        chat_id = run['chat_id']
                        deadline = time.monotonic()+10
                        while chat_id in server.active_chats and time.monotonic()<deadline:
                            time.sleep(.02)
                        self.assertEqual(server.agent.store.get(run['id'])['status'],'completed')
                        self.assertEqual(len(requests),step)
                        sent = requests[-1]
                        self.assertEqual('run_command' in {t['name'] for t in sent['tools']},not plan)
                        blocks = [b for m in sent['messages'] for b in m['content']]
                        self.assertEqual([b['signature'] for b in blocks if b['type']=='thinking'],
                                         ['signed-3'] if step==4 else [])
                        self.assertEqual([b['text'] for b in blocks if b.get('text','').startswith('answer-')],
                                         [f'answer-{n}' for n in range(1,step)])
            finally:
                server.server_close()

    def test_latest_models_and_effort_capabilities(self):
        with TemporaryDirectory() as temporary:
            marker=Path(temporary)/'marker';marker.touch()
            models=ClaudeModels(SimpleNamespace(path=marker,load=lambda:'sk-ant-disposable-unit'))
            with patch('agent.anthropic.read_object',side_effect=[
                {'data':[MODEL_INFO],'has_more':True,'last_id':'cursor'},
                {'data':[{'id':'claude-retired','lifecycle':'retired'}],'has_more':False},
            ]) as request:
                self.assertEqual(models.models(),[MODEL_INFO])
                self.assertIn('after_id=cursor',request.call_args.args[1])
                self.assertEqual(models.details(MODEL),MODEL_INFO)
        self.assertEqual(profile(MODEL_INFO)[0]['levels'],['low','high','xhigh'])
        self.assertEqual(thinking_config(MODEL_INFO,'xhigh',16384),
                         {'output_config':{'effort':'xhigh'},'thinking':{'type':'adaptive','display':'omitted'}})
        legacy={'capabilities':{'thinking':{'types':{'enabled':{'supported':True}}}}}
        self.assertEqual(thinking_config(legacy,'high',4096)['thinking']['budget_tokens'],4095)
        with self.assertRaises(APIError):thinking_config(MODEL_INFO,'minimal',4096)

    def test_messages_preserve_reasoning_and_put_tool_results_before_images(self):
        thought={'type':'thinking','thinking':'summary','signature':'signed'}
        history=[{'role':'user','content':'Goal'}, {'type':'reasoning','anthropic_block':thought},
                 {'type':'function_call','call_id':'a','name':'read_file','arguments':'{"path":"a"}'},
                 {'type':'function_call','call_id':'b','name':'read_file','arguments':'{"path":"b"}'},
                 {'type':'function_call_output','call_id':'a','output':'{"content":"ok"}'},
                 {'role':'user','content':[{'type':'input_image','image_url':'data:image/png;base64,YQ=='}]},
                 {'type':'function_call_output','call_id':'b','output':'{"error":"missing"}'}]
        messages=messages_for(history)
        self.assertEqual(messages[1]['content'][0],thought)
        blocks=messages[2]['content']
        self.assertEqual([b['type'] for b in blocks],['tool_result','tool_result','image'])
        self.assertTrue(blocks[1]['is_error'])
        self.assertEqual(blocks[2]['source']['media_type'],'image/png')

    def test_four_cache_markers_follow_tool_results_without_mutating_history(self):
        from agent.context import RUN_CONTEXT_PREFIX
        body = {'tools':[{'name':'first'}, {'name':'last'}], 'system':'base', 'messages':[
            {'role':'user','content':[{'type':'text','text':RUN_CONTEXT_PREFIX + 'project'}, {'type':'text','text':'question'}]},
            {'role':'assistant','content':[{'type':'thinking','thinking':'opaque'}, {'type':'tool_use','name':'read'}]},
            {'role':'user','content':[{'type':'tool_result','tool_use_id':'tool1','content':'result'}]},
        ]}
        first = cached_request(body)
        self.assertIn('cache_control', first['tools'][-1])
        self.assertIn('cache_control', first['system'][0])
        self.assertIn('cache_control', first['messages'][0]['content'][0])
        self.assertIn('cache_control', first['messages'][-1]['content'][0])
        self.assertNotIn('cache_control', first['messages'][1]['content'][0])
        self.assertNotIn('cache_control', body['messages'][-1]['content'][0])
        body['messages'].append({'role':'assistant','content':[{'type':'text','text':'next'}]})
        second = cached_request(body)
        self.assertNotIn('cache_control', second['messages'][-2]['content'][0])
        self.assertIn('cache_control', second['messages'][-1]['content'][0])
        self.assertEqual(second['messages'][0], first['messages'][0])

    def test_web_search_pause_citation_receipts_and_limits(self):
        tool={'type':'server_tool_use','id':'srvtoolu_1','name':'web_search','input':{'query':'primary source'}}
        citation={'type':'web_search_result_location','url':'https://example.invalid/article','title':'Article',
                  'encrypted_index':'opaque','cited_text':'Source'}
        streams=[stream([tool],'pause_turn','msg_paused'),
                 stream([{'type':'text','text':'Summary','citations':[citation]}],'end_turn','msg_search')]
        config={'model':MODEL,'reasoning_effort':'high','max_output_tokens':2000}
        requests=[]
        def reply(key,path,body,timeout):
            requests.append(json.loads(json.dumps(body)))
            return streams.pop(0)
        with patch('agent.anthropic.open_request',side_effect=reply):
            result=transport().generate([{'role':'user','content':'search'}],config,[{'type':'web_search'}],
                                        'Find sources.',lambda _:None,lambda:False,lambda _:None,purpose='web_search')
        self.assertEqual(requests[0]['tools'][0]['type'],'web_search_20250305')
        self.assertEqual(requests[1]['messages'][-1]['content'],[tool])
        self.assertEqual(result['usage']['total_tokens'],23)
        self.assertEqual(result['additional_receipts'][0]['id'],'msg_paused')
        self.assertEqual(result['items'][0]['content'][0]['annotations'][0]['url'],citation['url'])
        with patch('agent.anthropic.open_request',return_value=stream([{'type':'text','text':'Partial'}],'max_tokens')):
            with self.assertRaises(APIError) as failure:
                transport().generate([{'role':'user','content':'ask'}],config,[],'Help',lambda _:None,lambda:False,lambda _:None)
        self.assertEqual(failure.exception.status,422)
        self.assertEqual(failure.exception.receipt['usage']['input_tokens'],20)
        with patch('agent.anthropic.open_request') as request,self.assertRaises(Cancelled):
            transport().generate([],config,[],'Help',lambda _:None,lambda:True,lambda _:None)
        request.assert_not_called()

    def test_headless_tool_loop_and_usage_with_mocked_claude(self):
        with TemporaryDirectory() as temporary:
            root=Path(temporary);server=ChatServer(0,root/'data')
            try:
                server.agent.router.organizer.set_enabled(False)
                server.claude.key=lambda:'sk-ant-disposable-unit'
                server.claude.details=lambda _:MODEL_INFO
                project=server.agent.router.projects.create('Integration')
                server.agent.router.projects.configure(project['id'], {'evidence_level':'strict'})
                arguments={'steps':[{'title':'Run test','status':'completed'}]}
                answer={'sections':[{'text':'Claude task complete','kind':'unverified','evidence':[]}]}
                blocks=[[{'type':'thinking','thinking':'summary','signature':'signed'},
                         {'type':'tool_use','id':'toolu_a','name':'update_plan','input':arguments}],
                        [{'type':'tool_use','id':'toolu_b','name':'finish_answer','input':answer}]]
                requests=[]
                def reply(key,path,body,timeout):
                    requests.append(body)
                    return stream(blocks.pop(0),'tool_use','msg_'+str(len(requests)))
                with patch('agent.anthropic.open_request',side_effect=reply):
                    run=server.agent.create_headless({'project':project['id'],'model':MODEL,'prompt':'Run integration test',
                                                      'reasoning_effort':'high'})
                    deadline=time.monotonic()+10
                    while server.agent.store.get(run['id'])['status'] not in TERMINAL and time.monotonic()<deadline:
                        time.sleep(.02)
                    result=server.agent.result(run['id'])
                self.assertEqual(result['exit_status'],0,result['run'])
                self.assertIn('Claude task complete',result['answer'])
                self.assertEqual(requests[1]['messages'][-2]['content'][0]['signature'],'signed')
                self.assertEqual(requests[1]['messages'][-1]['content'][0]['tool_use_id'],'toolu_a')
                self.assertEqual(server.vault.get(run['chat_id'])['provider'],'anthropic')
                self.assertEqual(server.usage.summary()['by_model'][0]['provider'],'anthropic')
                self.assertEqual(server.usage.summary()['by_model'][0]['requests'],2)
            finally:
                server.server_close()

    def test_compaction_and_memory_organization_select_claude(self):
        from agent.context import compact
        from uuid import uuid4
        with TemporaryDirectory() as temporary:
            server=ChatServer(0,Path(temporary)/'data')
            try:
                organizer=server.agent.router.organizer
                organizer.set_enabled(False)
                organizer.cancelled.clear()
                server.claude.key=lambda:'sk-ant-disposable-unit'
                server.claude.details=lambda _:MODEL_INFO
                project=server.agent.router.projects.create('Memory')
                config={'model':MODEL,'reasoning_effort':'high','max_output_tokens':2000,'context_chars':10000}
                history=[{'role':'user','content':'earlier '+('a'*11500)},{'role':'assistant','content':'A'},
                         {'role':'user','content':'Do the task'}]
                run,_=server.agent.store.create('compaction','answer','test',config,history,project['id'])
                with patch('agent.anthropic.open_request',
                           return_value=stream([{'type':'text','text':'Earlier task summary'}],response_id='msg_compact')) as request:
                    compacted=compact(history,run,server.agent,server.agent.router.processes)
                sent=request.call_args.args[2]
                self.assertEqual(sent['model'],MODEL)
                self.assertEqual(sent['output_config']['effort'],'high')
                self.assertEqual(config['reasoning_effort'],'high')
                self.assertIn('Earlier task summary',compacted[0]['content'])
                self.assertEqual(compacted[-1]['content'],'Do the task')
                user_id,chat_id=str(uuid4()),str(uuid4())
                chat,_=server.vault.save({'id':chat_id,'title':'Model routing','model':MODEL,
                    'messages':[{'id':user_id,'role':'user','content':'Please use a terminal for my coding tasks.'}]})
                server.agent.router.projects.for_chat(project['id'],chat_id)
                refs=organizer._refs(chat,chat['messages'][0],project['id'])
                organizer.enqueue(refs,config)
                with server.agent.store.connect() as db:
                    row=db.execute('SELECT * FROM memory_jobs WHERE status=?',('queued',)).fetchone()
                self.assertIsNotNone(row)
                job=dict(row)
                for field in ('config','sources'):job[field]=json.loads(job[field])
                data={'type':'tool_use','name':'propose_memories','id':'toolu_memory','input':{'memories':[]}}
                with patch('agent.anthropic.open_request',return_value=stream([data],'tool_use','msg_memory')) as request:
                    organizer._work(job)
                self.assertEqual(request.call_args.args[2]['model'],MODEL)
                with server.agent.store.connect() as db:
                    receipt=db.execute('SELECT model,purpose FROM receipts WHERE id=?',('msg_memory',)).fetchone()
                self.assertEqual(tuple(receipt),(MODEL,'memory_organization'))
            finally:
                server.server_close()
