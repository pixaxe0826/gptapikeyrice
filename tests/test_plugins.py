import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest

from agent.store import RunStore
from agent.tools import ToolRouter
from knowledge import KnowledgeVault
from provider import APIError


class PluginTests(unittest.TestCase):
    def test_install_enable_use_scope_and_remove(self):
        with tempfile.TemporaryDirectory() as temporary:
            base=Path(temporary);data=base/'data';source=base/'sample'
            (source/'skills').mkdir(parents=True)
            (source/'commands').mkdir()
            (source/'plugin.json').write_text(json.dumps({'name':'sample','version':'1.0',
                'permissions':['skills','commands','mcp','hooks']}),encoding='utf-8')
            (source/'mcp.toml').write_text('[mcp_servers.echo]\ncommand="echo"\nenabled=false\n',encoding='utf-8')
            (source/'hooks.json').write_text('{"after_invalid":[]}',encoding='utf-8')
            (source/'skills'/'format.md').write_text('---\nname: Format\ndescription: Format the workspace\n---\nPrivate body',
                                                   encoding='utf-8')
            (source/'commands'/'check.md').write_text('Check {{arguments}}.',encoding='utf-8')
            store=RunStore(data)
            router=ToolRouter(SimpleNamespace(store=store,server=SimpleNamespace(vault=KnowledgeVault(data))),data,base/'app')
            try:
                project=router.projects.create()
                unrelated=router.projects.create()
                with self.assertRaises(APIError):
                    router.plugins.install(project['id'],str(source),'folder')
                (source/'hooks.json').write_text('{"pre_tool":[{"tool":"run_command","argv":["echo","ok"]}]}',encoding='utf-8')
                router.plugins.install(project['id'],str(source),'folder')
                self.assertEqual(router.plugins.catalog(project['id']),[])
                router.plugins.set_enabled(project['id'],'sample',True)
                self.assertEqual(router.plugins.catalog(project['id']),
                                 [{'id':'sample/format','name':'Format','description':'Format the workspace'}])
                self.assertEqual(router.plugins.catalog(unrelated['id']),[])
                from agent.tools import OPTIONAL_GROUPS
                palette = router.composer_catalog(project['id'], 'act')
                self.assertEqual(palette['groups']['git'], OPTIONAL_GROUPS['git'][0])
                self.assertNotIn('git', router.composer_catalog(project['id'], 'plan')['groups'])
                command = next(item for item in palette['commands'] if item['id']=='/sample/check')
                self.assertEqual(command['insert'], '/sample/check ')
                self.assertTrue(command['description'])
                self.assertNotIn('/sample/check', [item['id'] for item in router.composer_catalog(unrelated['id'],'act')['commands']])
                with self.assertRaises(APIError):
                    router.composer_catalog(project['id'], 'invalid')

                run={'project_id':project['id'],'id':'test'}
                loaded=router.execute('load_skill',{'skill':'sample/format'},run,lambda:False)
                self.assertIn('Private body',loaded['body'])
                self.assertEqual(router.plugins.expand(project['id'],'/sample/check\nsrc'), 'Check src.')
                self.assertIn('plugin-sample__echo',router.mcp.effective(project['id']))
                router.plugins.set_enabled(project['id'],'sample',False)
                self.assertNotIn('plugin-sample__echo',router.mcp.effective(project['id']))
                router.plugins.remove(project['id'],'sample')
                self.assertEqual(router.plugins.rows(project['id']),{})
            finally:
                router.close()
