"""Real browser history paging, source opening, export and continued conversation."""
import json
from pathlib import Path
import sys
import tempfile
import threading
import unittest

sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
import app
from agent.preview import packages
from runtime_paths import browser_executable
from test_chat_history import conversation,RecallTransport


class HistoryUITests(unittest.TestCase):
    def test_history_controls_export_and_send_in_the_same_chat(self):
        packages()
        from playwright.sync_api import sync_playwright
        with tempfile.TemporaryDirectory() as temp:
            server=app.ChatServer(0,Path(temp));server.agent.router.organizer.set_enabled(False)
            server.agent.router.projects.policy.configure({'execution':{'evidence_level':'strict'}})
            server.vault.rollover_messages=8;server.vault.retain_messages=2
            original=conversation();chat=server.vault.save(original)[0]
            server.store.save('sk-'+'X'*40)
            server.vault.semantic=None  # This lexical-history fixture never calls a real embeddings API.
            server.agent.transport=RecallTransport()
            thread=threading.Thread(target=server.serve_forever,daemon=True);thread.start()
            try:
                with sync_playwright() as p:
                    options=dict(headless=True);executable=browser_executable()
                    if executable:options['executable_path']=executable
                    browser=p.chromium.launch(**options)
                    try:
                        page=browser.new_page()
                        page.route('**/api/models',lambda route:route.fulfill(json={'models':[],'warnings':[]}))
                        page.goto(server.origin)
                        page.get_by_text('지속 대화',exact=True).click()
                        page.locator('.history-controls').wait_for()
                        self.assertEqual(page.locator('article[data-message-id="'+original['messages'][0]['id']+'"]').count(),0)
                        page.locator('[data-action="older-history"]').click()
                        page.get_by_text('우주선 이름은 새벽고래-7319야.',exact=True).wait_for()
                        with page.expect_download() as download:page.locator('#export').click()
                        exported=Path(download.value.path()).read_text(encoding='utf-8')
                        self.assertIn('새벽고래-7319',exported)
                        page.locator('#prompt').fill('전에 말한 우주선 이름이 뭐였지?')
                        page.locator('#send').click()
                        page.locator('.message.assistant .message-content p').filter(has_text='말씀하신 우주선 이름은 새벽고래-7319입니다.').wait_for(timeout=15000)
                        self.assertEqual(server.vault.all()[0]['id'],chat['id'])
                        self.assertEqual(len(server.vault.all()),1)
                        self.assertEqual(server.vault.get(chat['id'])['messages'][-1]['status'],'complete')
                        self.assertEqual(len(server.agent.transport.requests),1)
                    finally:browser.close()
            finally:server.shutdown();server.server_close();thread.join(3)


if __name__=='__main__':unittest.main()
