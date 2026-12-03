"""Disposable browser account: compact facts still open their complete source turn."""
from pathlib import Path
import sys
import tempfile
import threading
import unittest
from uuid import uuid4

sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
import app
from agent.memory_policy import SEPARATOR
from agent.preview import packages
from runtime_paths import browser_executable


class MemoryPolicyUITests(unittest.TestCase):
    def test_compressed_memory_opens_full_original_turn(self):
        packages()
        from playwright.sync_api import sync_playwright
        with tempfile.TemporaryDirectory() as temp:
            server=app.ChatServer(0,Path(temp));server.agent.router.organizer.set_enabled(False)
            quotes=['답변은 한국어로 해줘.','코드는 실행해서 확인해줘.']
            original=quotes[0]+'\n'+('오늘의 일회성 이야기입니다. '*20)+'\n'+quotes[1]
            message_id=str(uuid4())
            chat=server.vault.save(dict(id=str(uuid4()),title='기억 원문 확인',revision=0,shared=True,
                messages=[dict(id=message_id,role='user',status='complete',content=original)]))[0]
            project=server.agent.router.projects.for_chat(None,chat['id'],chat['title'])
            server.agent.router.memory.upsert('global',None,'test.preference',SEPARATOR.join(quotes),
                source_chat_id=chat['id'],source_message_id=message_id,evidence=original,fragments=quotes,
                facet=dict(section='self',topic_key='preferences',topic_title='선호',fact_type='preference',importance=3))
            thread=threading.Thread(target=server.serve_forever,daemon=True);thread.start()
            try:
                with sync_playwright() as p:
                    options=dict(headless=True);executable=browser_executable()
                    if executable:options['executable_path']=executable
                    browser=p.chromium.launch(**options)
                    try:
                        page=browser.new_page();page.goto(server.origin)
                        page.locator('#close-settings').click();page.locator('#knowledge').click()
                        page.locator('.personal-row').filter(has_text='선호').click()
                        card=page.locator('.personal-fact')
                        self.assertIn('원문 인용 압축',card.inner_text())
                        self.assertIn('[…]',card.inner_text())
                        card.get_by_role('button',name='원문 보기',exact=True).click()
                        article=page.locator(f'article[data-message-id="{message_id}"]')
                        article.wait_for()
                        self.assertIn('오늘의 일회성 이야기입니다.',article.inner_text())
                        self.assertIn(quotes[0],article.inner_text());self.assertIn(quotes[1],article.inner_text())
                        self.assertEqual(server.usage.summary()['requests'],0)
                    finally:browser.close()
            finally:server.shutdown();server.server_close();thread.join(3)


if __name__=='__main__':unittest.main()
