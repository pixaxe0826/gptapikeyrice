import os
from pathlib import Path
from tempfile import TemporaryDirectory
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from app import ChatServer
from runtime_paths import browser_executable
from test_anthropic import MODEL, MODEL_INFO


class ProviderSettingsUITests(unittest.TestCase):
    def test_connect_claude_and_display_mock_github_repositories(self):
        try:
            from playwright.sync_api import sync_playwright
        except ImportError:
            self.skipTest('Playwright is unavailable')
        with TemporaryDirectory(dir=os.environ.get('GPT_TEST_TMP')) as temporary:
            base=Path(temporary)
            server=ChatServer(0,base/'data')
            key_file=base/'mock-anthropic-marker'
            def save(key):
                key_file.touch()
            fake=SimpleNamespace(path=key_file,save=save,load=lambda:'sk-ant-mock-only')
            server.anthropic_store=server.claude.store=fake
            thread=threading.Thread(target=server.serve_forever,daemon=True)
            thread.start()
            try:
                with patch('agent.anthropic.read_object',return_value={'data':[MODEL_INFO],'has_more':False}), \
                     patch.object(server.agent.router.github,'profile',return_value={
                         'connected':True,'login':'fake-owner','repos':[{'full_name':'fake-owner/private',
                            'private':True,'html_url':'https://github.com/fake-owner/private'}]}), sync_playwright() as playwright:
                    executable=browser_executable()
                    if not executable and not Path(playwright.chromium.executable_path).exists():
                        self.skipTest('Chromium is unavailable')
                    browser=playwright.chromium.launch(executable_path=executable) if executable else playwright.chromium.launch()
                    try:
                        page=browser.new_page()
                        page.goto(server.origin)
                        page.locator('#settings-dialog summary').get_by_text('Anthropic API 키',exact=True).click()
                        page.locator('#anthropic-key').fill('sk-ant-mock-only')
                        page.locator('#anthropic-key').locator('xpath=ancestor::form').get_by_role('button',name='Claude 키 저장').click()
                        page.wait_for_function("(model)=>document.querySelector('#model-id').value===model",arg=MODEL)
                        self.assertEqual(page.locator('#anthropic-key').input_value(),'')
                        page.locator('#settings-dialog summary').get_by_text('GitHub',exact=True).click()
                        page.get_by_role('link',name='fake-owner/private · 비공개').wait_for()
                        page.locator('#save-key').click()
                        page.locator('#settings-dialog').wait_for(state='hidden')
                        self.assertEqual(server.settings.load()['provider'],'anthropic')
                    finally:
                        browser.close()
            finally:
                server.shutdown()
                server.server_close()
                thread.join(5)
