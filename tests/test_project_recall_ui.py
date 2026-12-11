"""Two chats, one project: automatic recall, snapshot preview and exact-message deep links."""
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
from test_chat_history import conversation,message
from test_semantic_history import FixtureEmbeddings,SemanticTransport,FACT,QUERY


class ProjectRecallUITests(unittest.TestCase):
    def test_answer_citation_preview_and_direct_link_open_archived_peer_message(self):
        packages()
        from playwright.sync_api import sync_playwright
        with tempfile.TemporaryDirectory() as temp:
            server=app.ChatServer(0,Path(temp));router=server.agent.router;router.organizer.set_enabled(False)
            router.projects.policy.configure({'execution':{'evidence_level':'strict'}})
            server.vault.rollover_messages=8;server.vault.retain_messages=2
            project=router.projects.create('공유 작업')
            original=conversation();original['title']='운동 회의록';original['messages'][0]['content']=FACT
            source=server.vault.save(original)[0];router.projects.for_chat(project['id'],source['id'])
            chat=server.vault.save(dict(id=str(uuid4()),revision=0,title='작업 대화',shared=True,messages=[message('작업 시작')]))[0]
            router.projects.for_chat(project['id'],chat['id'])
            server.store.save('sk-'+'X'*40);server.vault.semantic=SemanticHistory(server.vault,FixtureEmbeddings())
            server.agent.transport=SemanticTransport()
            thread=threading.Thread(target=server.serve_forever,daemon=True);thread.start()
            try:
                with sync_playwright() as p:
                    options=dict(headless=True);executable=browser_executable()
                    if executable:options['executable_path']=executable
                    browser=p.chromium.launch(**options)
                    try:
                        page=browser.new_page();page.route('**/api/models',lambda route:route.fulfill(json={'models':[],'warnings':[]}))
                        page.goto(server.origin);page.get_by_text('작업 대화',exact=True).click()
                        page.locator('#prompt').fill("지난번 대화에서 " + QUERY);page.locator('#send').click()
                        answer=page.locator('.message.assistant .message-content')
                        answer.get_by_text('강변에서 30분 달리기, 별명은 파란혜성입니다.',exact=False).wait_for(timeout=15000)
                        citation=answer.locator('a[href^="/api/evidence/"]')
                        self.assertEqual(citation.inner_text(), '[1]')
                        self.assertIn('운동 회의록 · 사용자 · 메시지 1',citation.get_attribute('aria-label'))
                        citation.click()
                        preview=page.locator('.evidence-preview')
                        preview.get_by_text('운동 회의록',exact=True).wait_for()
                        self.assertIn(FACT,preview.locator('pre').inner_text())
                        preview.get_by_role('link',name='대화에서 열기',exact=True).click()
                        target='article[data-message-id="'+original['messages'][0]['id']+'"]'
                        page.locator(target+'.source-focus').wait_for();self.assertIn(FACT,page.locator(target).inner_text())
                        # The inline link also goes directly to the exact original, without opening the preview.
                        page.get_by_text('작업 대화',exact=True).click()
                        direct=page.locator('.message.assistant .message-content').get_by_role('link',name='원문 발언 열기',exact=True)
                        href=direct.get_attribute('href');self.assertEqual(href,'/?chat_id='+source['id']+'&message_id='+original['messages'][0]['id'])
                        direct.click();page.locator(target+'.source-focus').wait_for()
                        # A copied/new-tab link survives a fresh app load and still loads compressed history.
                        fresh=browser.new_page();fresh.route('**/api/models',lambda route:route.fulfill(json={'models':[],'warnings':[]}))
                        fresh.goto(server.origin+href);fresh.locator(target+'.source-focus').wait_for()
                        self.assertIn(FACT,fresh.locator(target).inner_text())
                        self.assertEqual(len(server.vault.all()),2);self.assertEqual(len(server.agent.transport.requests),1)
                    finally:browser.close()
            finally:server.shutdown();server.server_close();thread.join(3)


if __name__=='__main__':unittest.main()
