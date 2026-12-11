"""Actual browser: paraphrased question recovers an archived fact in the same chat."""
from pathlib import Path
import sys
import tempfile
import threading
import unittest

sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
import app
from agent.preview import packages
from agent.semantic import SemanticHistory
from runtime_paths import browser_executable
from test_chat_history import conversation
from test_semantic_history import FixtureEmbeddings,SemanticTransport,FACT,QUERY


class SemanticUITests(unittest.TestCase):
    def test_paraphrase_send_and_original_evidence_in_browser(self):
        packages()
        from playwright.sync_api import sync_playwright
        with tempfile.TemporaryDirectory() as temp:
            server=app.ChatServer(0,Path(temp));server.agent.router.organizer.set_enabled(False)
            server.agent.router.projects.policy.configure({'execution':{'evidence_level':'strict'}})
            server.vault.rollover_messages=8;server.vault.retain_messages=2
            original=conversation();original['messages'][0]['content']=FACT;chat=server.vault.save(original)[0]
            server.store.save('sk-'+'X'*40)
            server.vault.semantic=SemanticHistory(server.vault,FixtureEmbeddings());server.agent.transport=SemanticTransport()
            thread=threading.Thread(target=server.serve_forever,daemon=True);thread.start()
            try:
                with sync_playwright() as p:
                    options=dict(headless=True);executable=browser_executable()
                    if executable:options['executable_path']=executable
                    browser=p.chromium.launch(**options)
                    try:
                        page=browser.new_page();page.route('**/api/models',lambda route:route.fulfill(json={'models':[],'warnings':[]}))
                        page.goto(server.origin);page.get_by_text('지속 대화',exact=True).click()
                        page.locator('#prompt').fill(QUERY);page.locator('#send').click()
                        page.locator('.message.assistant .message-content p').filter(has_text='강변에서 30분 달리기, 별명은 파란혜성입니다.').wait_for(timeout=15000)
                        self.assertEqual(server.vault.all()[0]['id'],chat['id']);self.assertEqual(len(server.vault.all()),1)
                        self.assertIn(FACT,server.agent.transport.requests[0][0][0]['content'])
                        with server.agent.store.connect() as db:
                            count=db.execute("SELECT count(*) FROM evidence_sources WHERE kind='chat_message' AND snapshot=?",(FACT,)).fetchone()[0]
                        self.assertGreater(count,0)
                        page.locator('[data-action="older-history"]').click()
                        page.locator('article[data-message-id="'+original['messages'][0]['id']+'"] .message-content').filter(has_text=FACT).wait_for()
                    finally:browser.close()
            finally:server.shutdown();server.server_close();thread.join(3)


if __name__=='__main__':unittest.main()
