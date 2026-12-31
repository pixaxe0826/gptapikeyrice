"""Chromium coverage for the production Settings and Usage follow-ups."""
from datetime import timedelta
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import threading
import unittest
from unittest.mock import patch

import account
from agent.preview import packages
from app import ChatServer
from runtime_paths import browser_executable
from server_auth import ServerAuth


class ProductionFollowupsUITests(unittest.TestCase):
    def test_settings_sessions_and_usage_in_both_themes_and_widths(self):
        packages()
        from playwright.sync_api import expect, sync_playwright

        password = 'disposable-browser-password'
        directory = os.environ.get('GPT_FOLLOWUPS_SCREENSHOTS')
        captures = Path(directory) if directory else None
        if captures:
            captures.mkdir(parents=True, exist_ok=True)
        models = ['gpt-6.1-sol', 'gpt-4.1', 'claude-sonnet-4-6', 'gpt-4o-mini-tts',
                  'gpt-4o-mini-transcribe-2025-12-15', 'text-embedding-3-small']
        with TemporaryDirectory() as temp:
            root = Path(temp)
            ServerAuth(root).set_password(password)
            server = ChatServer(0, root, auth_required=True)
            server.agent.router.organizer.set_enabled(False)
            usage = {'input_tokens': 86, 'output_tokens': 14, 'total_tokens': 100}
            previous = account.utc_now().replace(day=1) - timedelta(days=1)
            with patch('account.utc_now', return_value=previous):
                server.usage.record('previous', 'gpt-6.1-sol', usage, 'verification')
            server.usage.record('legacy', 'gpt-6.1-sol', usage)
            server.usage.record('chat', 'gpt-6.1-sol', usage, 'tool_loop')
            server.usage.record('job', 'claude-sonnet-4-6', usage, 'memory_organization')
            server.usage.record('compact', 'gpt-6.1-sol', usage, 'compaction')
            server.usage.record('embed', 'text-embedding-3-small', usage, 'embeddings')
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                with sync_playwright() as playwright:
                    options = {'headless': True}
                    if executable := browser_executable():
                        options['executable_path'] = executable
                    browser = playwright.chromium.launch(**options)
                    try:
                        for viewport, (width, height) in {'desktop':(1440,1000), 'mobile':(390,844)}.items():
                            for theme in ('light','dark'):
                                with self.subTest(viewport=viewport, theme=theme):
                                    server.settings.save({'model':'gpt-6.1-sol'})
                                    tablet = 'gpt_local_session=' + server.auth.login(password, 'iPad Safari/604')
                                    phone = 'gpt_local_session=' + server.auth.login(password, 'Android Chrome/130')
                                    page = browser.new_page(viewport={'width':width, 'height':height})
                                    page_errors = []
                                    page.on('pageerror', lambda exc: page_errors.append(str(exc)))
                                    def screenshot(section):
                                        if captures:
                                            page.screenshot(path=str(captures / f'{viewport}-{theme}-{section}.png'))
                                    try:
                                        page.add_init_script(
                                            'localStorage.setItem("gpt-local.preferences.v1", ' +
                                            json.dumps(json.dumps({'theme':theme, 'recentModels':['gpt-4.1']})) + ')')
                                        def status(route):
                                            response = route.fetch()
                                            route.fulfill(response=response, json=dict(
                                                response.json(), configured=True, anthropic_configured=True))
                                        page.route('**/api/status', status)
                                        page.route('**/api/models', lambda route: route.fulfill(
                                            json={'models':[{'id':model} for model in models]}))
                                        page.route('**/api/providers/anthropic', lambda route: route.fulfill(
                                            json={'configured':True}))
                                        page.goto(server.origin + '/login')
                                        page.locator('#password').fill(password)
                                        page.get_by_role('button', name='로그인', exact=True).click()
                                        page.wait_for_url(server.origin + '/')
                                        page.locator('#open-model-settings').click()
                                        page.locator('#quick-model-full-settings').click()
                                        expect(page.locator('html')).to_have_attribute('data-theme', theme)
                                        expect(page.get_by_role('radio', name='claude-sonnet-4-6')).to_be_visible()
                                        other = page.locator('.settings-other-models')
                                        expect(other).to_have_attribute('aria-expanded', 'false')
                                        expect(page.locator('#other-model-options')).to_be_hidden()
                                        screenshot('models')
                                        search = page.locator('#model-search')
                                        search.fill('2025-12-15')
                                        transcribe = page.get_by_role('radio', name='gpt-4o-mini-transcribe-2025-12-15')
                                        expect(transcribe).to_be_visible()
                                        transcribe.check()
                                        expect(page.locator('#model-id')).to_have_value(models[4])
                                        search.fill('')
                                        expect(other).to_have_attribute('aria-expanded', 'true')
                                        expect(transcribe).to_be_checked()
                                        screenshot('other-selected')

                                        page.locator('[data-settings-page="policy"]').click()
                                        expect(page.locator('#policy-rules-empty')).to_be_visible()
                                        expect(page.locator('#policy-rule-table')).to_be_hidden()
                                        screenshot('rules-empty')
                                        page.locator('#policy-add-rule').click()
                                        expect(page.locator('#policy-rules-empty')).to_be_hidden()
                                        expect(page.locator('#policy-rule-table')).to_be_visible()
                                        page.get_by_role('button', name='규칙 삭제').click()
                                        expect(page.locator('#policy-rules-empty')).to_be_visible()

                                        page.locator('[data-settings-page="account"]').click()
                                        session_list = page.locator('#account-session-list')
                                        expect(session_list.get_by_text('현재 세션')).to_have_count(1)
                                        expect(session_list.locator('li')).to_have_count(3)
                                        screenshot('sessions')
                                        session_list.locator('li').filter(has_text='iPad').get_by_role(
                                            'button', name='이 세션 로그아웃').click()
                                        dialog = page.locator('#confirm-dialog')
                                        dialog.get_by_role('button', name='로그아웃', exact=True).click()
                                        expect(session_list.locator('li')).to_have_count(2)
                                        self.assertFalse(server.auth.authenticated(tablet))
                                        page.locator('#account-revoke-others').click()
                                        dialog.get_by_role('button', name='로그아웃', exact=True).click()
                                        expect(session_list.locator('li')).to_have_count(1)
                                        self.assertFalse(server.auth.authenticated(phone))

                                        page.keyboard.press('Escape')
                                        if viewport == 'mobile':
                                            page.locator('#menu').click()
                                        page.locator('#usage').click()
                                        purpose = page.locator('#usage-by-purpose')
                                        expect(purpose.get_by_text('미분류')).to_be_visible()
                                        expect(purpose.get_by_text('자동 처리')).to_have_count(3)
                                        expect(page.locator('#usage-by-model li').first).to_contain_text('입력 258 · 출력 42 · 요청 3건')
                                        screenshot('usage')
                                        page.locator('#usage-window').select_option('previous')
                                        expect(purpose.get_by_text('검증', exact=True)).to_be_visible()
                                        expect(page.locator('#local-requests')).to_have_text('1')
                                        self.assertEqual(page_errors, [])
                                        # End the fixture browser's current session for the next viewport.
                                        page.evaluate('() => window.GPTAgent.api("/api/auth/logout", {})')
                                    finally:
                                        page.close()
                    finally:
                        browser.close()
            finally:
                server.shutdown()
                server.server_close()
                thread.join(3)
