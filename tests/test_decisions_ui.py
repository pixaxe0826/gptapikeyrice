"""Actual browser shows the changed decision and opens both exact source messages."""
from pathlib import Path
import sys
import tempfile
import threading
import unittest
from uuid import uuid4

sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
import app
from agent.preview import packages
from agent.semantic import SemanticHistory
from runtime_paths import browser_executable
from test_chat_history import message
from test_semantic_history import FixtureEmbeddings
from test_decisions import source_chat,OLD,NEW,QUERY,DecisionTransport


class DecisionUITests(unittest.TestCase):
    def test_latest_decision_diff_and_two_deep_links(self):
        packages()
        from playwright.sync_api import sync_playwright
        with tempfile.TemporaryDirectory() as temp:
            server=app.ChatServer(0,Path(temp));router=server.agent.router;router.organizer.set_enabled(False)
            router.projects.policy.configure({'execution':{'evidence_level':'strict'}})
            project=router.projects.create('서버 작업')
            old=source_chat(server,project,OLD,'이전 회의','2026-11-01T01:00:00+00:00')
            latest=source_chat(server,project,NEW,'최근 회의','2026-11-02T01:00:00+00:00')
            chat=server.vault.save(dict(id=str(uuid4()),revision=0,title='현재 작업',shared=True,messages=[message('작업 시작')]))[0]
            router.projects.for_chat(project['id'],chat['id']);server.store.save('sk-'+'X'*40)
            server.vault.semantic=SemanticHistory(server.vault,FixtureEmbeddings());server.agent.transport=DecisionTransport()
            thread=threading.Thread(target=server.serve_forever,daemon=True);thread.start()
            try:
                with sync_playwright() as p:
                    options=dict(headless=True);executable=browser_executable()
                    if executable:options['executable_path']=executable
                    browser=p.chromium.launch(**options)
                    try:
                        page=browser.new_page();page.route('**/api/models',lambda route:route.fulfill(json={'models':[],'warnings':[]}))
                        page.goto(server.origin);page.get_by_text('현재 작업',exact=True).click()
                        page.locator('#prompt').fill(QUERY);page.locator('#send').click()
                        answer=page.locator('.message.assistant .message-content')
                        answer.get_by_text('서버 포트 · 결정 변경',exact=True).wait_for(timeout=15000)
                        table=answer.locator('table');self.assertIn(OLD,table.inner_text());self.assertIn(NEW,table.inner_text())
                        self.assertEqual(table.locator('tbody tr').count(),2)
                        for source in (old,latest):
                            href='/?chat_id='+source['id']+'&message_id='+source['messages'][0]['id']
                            page.locator('.message.assistant .message-content table a[href="'+href+'"]').click()
                            page.locator('article[data-message-id="'+source['messages'][0]['id']+'"].source-focus').wait_for()
                            page.get_by_text('현재 작업',exact=True).click()
                        self.assertEqual(len(server.agent.transport.requests),1)
                    finally:browser.close()
            finally:server.shutdown();server.server_close();thread.join(3)


if __name__=='__main__':unittest.main()
