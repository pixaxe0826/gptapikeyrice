"""Browser login and password rotation flows with disposable local accounts."""
import json
import os
from pathlib import Path
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch
from urllib import request,error

sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
import app
from server_auth import PASSWORD_MINIMUM_ENV, ServerAuth
from agent.preview import packages
from runtime_paths import browser_executable

class PasswordUITests(unittest.TestCase):
    def test_cross_site_link_recovers_existing_strict_session(self):
        packages()
        from playwright.sync_api import sync_playwright

        navigation = {}

        class ObservedHandler(app.Handler):
            def guard(self, *, mutation=False):
                if self.command == "GET" and self.path == "/" and self.headers.get("Sec-Fetch-Site") == "cross-site":
                    navigation.update(
                        mode=self.headers.get("Sec-Fetch-Mode"),
                        destination=self.headers.get("Sec-Fetch-Dest"),
                        has_cookie="Cookie" in self.headers,
                    )
                super().guard(mutation=mutation)

        password = "Disposable-browser-password-1026"
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            ServerAuth(root).set_password(password)
            server = app.ChatServer(0, root, auth_required=True)
            server.RequestHandlerClass = ObservedHandler
            server.agent.router.organizer.set_enabled(False)
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                with sync_playwright() as playwright:
                    options = {"headless": True}
                    if executable := browser_executable():
                        options["executable_path"] = executable
                    browser = playwright.chromium.launch(**options)
                    try:
                        page = browser.new_page()
                        home = server.origin + "/"
                        page.goto(server.origin + "/login")
                        page.locator("#password").fill(password)
                        page.get_by_role("button", name="로그인", exact=True).click()
                        page.wait_for_url(home)

                        external = f"http://localhost:{server.server_port}/external-link"
                        page.route(external, lambda route: route.fulfill(
                            content_type="text/html", body=f'<a href="{home}">Open GPT Local</a>',
                        ))
                        page.goto(external)
                        with page.expect_response(lambda response: response.url == home and response.status == 303):
                            with page.expect_response(lambda response: response.url == home and response.status == 200):
                                page.get_by_role("link", name="Open GPT Local").click()
                        page.wait_for_url(home)
                        self.assertEqual(navigation, {
                            "mode": "navigate", "destination": "document", "has_cookie": False,
                        })
                    finally:
                        browser.close()
            finally:
                server.shutdown()
                server.server_close()
                thread.join(3)

    def test_settings_rotation_redirects_and_requires_new_password(self):
        packages()
        from playwright.sync_api import sync_playwright
        old='Disposable-browser-password-1026';new='New-pass'
        with tempfile.TemporaryDirectory() as temp,patch.dict(os.environ,{PASSWORD_MINIMUM_ENV:'8'}):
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
                        page.locator('[data-settings-page=account]').click()
                        page.locator('#change-password').click()
                        self.assertEqual(page.request.get(server.origin+'/api/runtime').json()['min_password_length'],8)
                        self.assertEqual(page.locator('#new-password-label').inner_text(),'새 비밀번호 · 8자 이상')
                        for field in ('new-password','confirm-password'):
                            self.assertEqual(page.locator('#'+field).get_attribute('minlength'),'8')
                            page.locator('#'+field).fill('7-short')
                            self.assertTrue(page.locator('#'+field).evaluate('input => input.validity.tooShort'))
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
