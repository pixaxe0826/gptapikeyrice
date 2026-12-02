"""Real browser rotation flow with a disposable local account, never user credentials."""
import json
from pathlib import Path
import sys
import tempfile
import threading
import unittest
from urllib import request,error

sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
import app
from server_auth import ServerAuth
from agent.preview import packages
from runtime_paths import browser_executable

class PasswordUITests(unittest.TestCase):
    def test_settings_rotation_redirects_and_requires_new_password(self):
        packages()
        from playwright.sync_api import sync_playwright
        old='Disposable-browser-password-1026';new='New-disposable-browser-password-2026'
        with tempfile.TemporaryDirectory() as temp:
            root=Path(temp);ServerAuth(root).set_password(old)
            server=app.ChatServer(0,root,auth_required=True);server.agent.router.organizer.set_enabled(False)
            thread=threading.Thread(target=server.serve_forever,daemon=True);thread.start()
            try:
                with sync_playwright() as playwright:
                    executable=browser_executable();options={'headless':True}
                    if executable:options['executable_path']=executable
                    browser=playwright.chromium.launch(**options)
                    try:
                        context=browser.new_context();page=context.new_page();page.goto(server.origin)
                        page.locator('#password').fill(old);page.get_by_role('button',name='로그인',exact=True).click()
                        page.wait_for_url(server.origin+'/')
                        page.locator('#change-password').click()
                        page.locator('#current-password').fill(old)
                        page.locator('#new-password').fill(new);page.locator('#confirm-password').fill(new)
                        page.locator('#save-password').click();page.wait_for_url('**/login?changed=1')
                        self.assertIn('비밀번호가 변경되었습니다',page.get_by_role('status').inner_text())
                        self.assertFalse(any(c['name']=='gpt_local_session' for c in context.cookies()))
                        page.locator('#password').fill(old);page.get_by_role('button',name='로그인',exact=True).click()
                        page.locator('#error').get_by_text('비밀번호가 맞지 않습니다.',exact=True).wait_for()
                        page.locator('#password').fill(new);page.get_by_role('button',name='로그인',exact=True).click()
                        page.wait_for_url(server.origin+'/')
                        self.assertEqual(server.usage.summary()['requests'],0)
                    finally:browser.close()
            finally:server.shutdown();server.server_close();thread.join(3)

if __name__=='__main__':unittest.main()
