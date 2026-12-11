from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase

from agent.worker_checks import probe
from agent.workers import resolve
from config import DEFAULT_MODEL
from knowledge import KnowledgeVault
from test_workers import report, response


class WorkerSettingsTests(TestCase):
    def test_settings_precedence_and_legacy_chat_default(self):
        parent={'model':DEFAULT_MODEL,'reasoning_effort':'low'}
        inherited=resolve(parent,{}, {})
        self.assertFalse(inherited['enabled'])
        self.assertEqual(inherited['default'],parent)
        self.assertEqual(resolve(parent,{}, {'default':{'model':'','reasoning_effort':'default'}})['default'],parent)
        project={'workers':{'enabled':True,'concurrency':2,'light':{'model':'gpt-fixture','reasoning_effort':'low'}}}
        effective=resolve(parent,project,{'enabled':False,'concurrency':3})
        self.assertFalse(effective['enabled'])
        self.assertEqual(effective['concurrency'],3)
        self.assertEqual(effective['light']['model'],'gpt-fixture')
        with TemporaryDirectory() as directory:
            vault=KnowledgeVault(Path(directory))
            chat={'id':'c3ef539c-e8ce-49dc-9402-ce71d218c216','title':'Old chat','messages':[]}
            saved,_=vault.save(chat)
            self.assertNotIn('subagents',saved)
            saved,_=vault.save(dict(saved,subagents=True))
            self.assertTrue(vault.get(chat['id'])['subagents'])

    def test_model_probe_validates_two_spawn_free_calls(self):
        def generate(history,config,tools,*args,purpose):
            self.assertEqual(purpose,'subagent.model_check')
            name=tools[0]['name']
            return response(config['model'],name,{'path':'fixture.txt'} if name=='read_fixture' else report())
        verdict=probe(SimpleNamespace(generate=generate),DEFAULT_MODEL,'default')
        self.assertEqual((verdict['passed'],verdict['total'],verdict['rate']),(2,2,1))
