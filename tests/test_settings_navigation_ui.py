"""Exercise the settings surface in Chromium and optionally capture QA screenshots."""
from contextlib import ExitStack
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import threading
import unittest

from agent.preview import packages
from app import ChatServer
from runtime_paths import browser_executable
from server_auth import ServerAuth


SECTIONS = {
    'model': '01-model',
    'keys': '02-provider-keys',
    'integrations': '03-integrations',
    'policy': '04-policy',
    'notifications': '05-notifications',
    'display': '06-display',
    'account': '07-account',
    'data': '08-data',
}


class SettingsNavigationUITests(unittest.TestCase):
    def test_sections_at_desktop_and_mobile_in_both_themes(self):
        packages()
        from playwright.sync_api import expect, sync_playwright

        screenshot_root = os.environ.get('GPT_SETTINGS_SCREENSHOTS')
        screenshots = Path(screenshot_root) if screenshot_root else None
        if screenshots:
            screenshots.mkdir(parents=True, exist_ok=True)
        password = 'Isolated-browser-fixture-password'
        with TemporaryDirectory() as temp, ExitStack() as cleanup:
            root = Path(temp)
            ServerAuth(root).set_password(password)
            server = ChatServer(0, root, auth_required=True)
            cleanup.callback(server.server_close)
            router = server.agent.router
            router.organizer.set_enabled(False)
            server.settings.save({'model':'gpt-6.2-sol', 'reasoning_effort':'xhigh'})
            router.mcp.put('', 'echo-example', {'command':'python', 'args':['echo.py']})
            router.policy.configure({
                'rules': [{'tool':'git_push', 'decision':'ask'}],
                'execution': {'check_command':['python', '-m', 'unittest']},
            })
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            cleanup.callback(thread.join, 3)
            cleanup.callback(server.shutdown)

            def status(route):
                response = route.fetch()
                data = response.json()
                data.update(configured=True, anthropic_configured=True)
                data['storage'].update(key_backend='AES-GCM encrypted files', server_hosted=True,
                                       data_directory='/home/pixaxe/services/gpt-local/data')
                route.fulfill(response=response, json=data)

            def setup(page, theme):
                page.route('**/api/status', status)
                page.route('**/api/models', lambda route: route.fulfill(json={
                    'models': [{'id':name, 'provider':provider} for name,provider in [
                        ('gpt-6.2-sol','openai'), ('gpt-6.1-sol','openai'), ('gpt-6.2-astra','openai'),
                        ('claude-sonnet-4-6','anthropic'), ('claude-opus-4-6','anthropic'),
                    ]], 'fetched_at':'2026-12-10T10:00:00Z',
                }))
                page.route('**/api/providers/anthropic', lambda route: route.fulfill(json={'configured':True}))
                page.route('**/api/github?page=1', lambda route: route.fulfill(json={
                    'connected':True, 'login':'demo-workspace',
                    'repos':[{'full_name':'demo-workspace/sample-app', 'private':True, 'html_url':''}],
                }))
                page.add_init_script("""
                    if (!localStorage.getItem('gpt-local.preferences.v1'))
                      localStorage.setItem('gpt-local.preferences.v1', %s);
                """ % json.dumps(json.dumps({'theme':theme, 'recentModels':['gpt-6.1-sol']})))
                page.goto(server.origin + '/login')
                page.locator('#password').fill(password)
                page.get_by_role('button', name='로그인', exact=True).click()
                page.wait_for_url(server.origin + '/')
                page.locator('#open-model-settings').click()
                page.locator('#quick-model-full-settings').click()
                expect(page.locator('html')).to_have_attribute('data-theme', theme)

            def nav(page, key):
                page.locator('[data-settings-page="' + key + '"]').click()
                expect(page.locator('[data-settings-panel="' + key + '"]')).to_be_visible()
                expect(page.locator('[data-settings-page="' + key + '"]')).to_have_attribute('aria-current', 'true')

            with sync_playwright() as playwright:
                options = {'headless':True}
                if executable := browser_executable():
                    options['executable_path'] = executable
                browser = playwright.chromium.launch(**options)
                try:
                    for viewport, (width, height) in {'desktop':(1440,1000), 'mobile':(390,844)}.items():
                        for theme in ('light','dark'):
                            with self.subTest(viewport=viewport, theme=theme):
                                page = browser.new_page(viewport={'width':width, 'height':height})
                                errors = []
                                page.on('pageerror', lambda error: errors.append(str(error)))
                                try:
                                    setup(page, theme)
                                    for section, filename in SECTIONS.items():
                                        nav(page, section)
                                        if section == 'model':
                                            expect(page.get_by_role('radio', name='gpt-6.2-sol', exact=True)).to_be_checked()
                                            expect(page.locator('#save-key')).to_be_hidden()
                                        if section == 'keys':
                                            expect(page.locator('#anthropic-badge')).to_have_text('연결됨')
                                            expect(page.locator('#key-storage-fact')).to_have_text('AES-GCM 암호화 파일')
                                        if section == 'integrations':
                                            expect(page.get_by_text('demo-workspace/sample-app · 비공개')).to_be_visible()
                                        if section == 'policy':
                                            expect(page.get_by_role('textbox', name='도구 패턴', exact=True)).to_have_value('git_push')
                                        if section == 'notifications':
                                            expect(page.locator('#test-webhook')).to_be_disabled()
                                            expect(page.locator('#webhook-test-help')).to_contain_text('주소를 저장한 뒤')
                                        if section == 'account':
                                            expect(page.locator('#change-password')).to_be_visible()
                                            expect(page.locator('#logout')).to_be_visible()
                                        self.assertTrue(page.locator('#settings-dialog').evaluate('el => el.scrollWidth <= el.clientWidth + 1'))
                                        self.assertTrue(page.locator('.settings-scroll').evaluate('el => el.scrollWidth <= el.clientWidth + 1'))
                                        if screenshots:
                                            page.screenshot(path=str(screenshots / f'{viewport}-{theme}-{filename}.png'), animations='disabled')
                                    nav(page, 'integrations')
                                    page.locator('#settings-mcp').click()
                                    expect(page.locator('#mcp-settings [data-server="echo-example"]')).to_be_visible()
                                    page.locator('#mcp-new').click()
                                    expect(page.locator('#mcp-args')).to_be_visible()
                                    expect(page.locator('#mcp-trusted')).not_to_be_checked()
                                    self.assertGreater(float(page.locator('#mcp-args').evaluate(
                                        "el => parseFloat(getComputedStyle(el).borderTopWidth)"
                                    )), 0)
                                    if screenshots:
                                        page.screenshot(path=str(screenshots / f'{viewport}-{theme}-03b-mcp.png'), animations='disabled')
                                        page.locator('#mcp-trusted').scroll_into_view_if_needed()
                                        page.screenshot(path=str(screenshots / f'{viewport}-{theme}-03d-mcp-trust.png'), animations='disabled')
                                    page.locator('#settings-plugins').click()
                                    expect(page.locator('#plugin-settings')).to_be_visible()
                                    if screenshots:
                                        page.screenshot(path=str(screenshots / f'{viewport}-{theme}-03c-plugins.png'), animations='disabled')
                                    nav(page, 'model')
                                    if viewport == 'desktop' and theme == 'light':
                                        page.locator('#model-search').fill('gpt-6.1')
                                        picker = page.get_by_role('radio', name='gpt-6.1-sol', exact=True)
                                        picker.focus()
                                        page.keyboard.press('Space')
                                        expect(picker).to_be_checked()
                                        expect(page.locator('#model-saved')).to_have_text('저장됨')
                                        self.assertEqual(server.settings.load()['model'], 'gpt-6.1-sol')
                                        page.locator('#model-search').fill('')
                                        page.get_by_role('radio', name='gpt-6.2-sol', exact=True).check()
                                        expect(page.locator('#model-id')).to_have_value('gpt-6.2-sol')
                                        page.locator('#output-limit').fill('8192')
                                        expect(page.locator('#save-key')).to_be_visible()
                                        page.keyboard.press('Escape')
                                        expect(page.locator('#confirm-dialog')).to_be_visible()
                                        page.locator('#confirm-cancel').click()
                                        expect(page.locator('#confirm-dialog')).to_be_hidden()
                                        expect(page.locator('#output-limit')).to_have_value('8192')
                                        page.keyboard.press('Escape')
                                        page.locator('#confirm-ok').click()
                                        expect(page.locator('#settings-dialog')).to_be_hidden()
                                        page.locator('#open-model-settings').click()
                                        page.locator('#quick-model-full-settings').click()
                                        expect(page.locator('#output-limit')).not_to_have_value('8192')
                                        nav(page, 'notifications')
                                        page.locator('#browser-events').get_by_role('switch', name='작업 완료').check()
                                        expect(page.locator('#notifications-status')).to_have_text('저장됨')
                                        self.assertEqual(server.notifications.settings()['browser_events'], ['completed'])
                                    page.keyboard.press('Escape')
                                    expect(page.locator('#settings-dialog')).to_be_hidden()
                                    self.assertEqual(errors, [])
                                finally:
                                    page.close()
                finally:
                    browser.close()
