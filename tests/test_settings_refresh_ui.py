"""Chromium checks for the first-load gate, global forms, and evidence rendering."""
from contextlib import ExitStack
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import threading
import unittest
from uuid import uuid4

from app import ChatServer
from agent.preview import packages
from runtime_paths import browser_executable
from test_mcp import ECHO


class SettingsRefreshUITests(unittest.TestCase):
    def test_narrow_settings_global_setup_and_evidence_in_both_themes(self):
        packages()
        from playwright.sync_api import sync_playwright

        with TemporaryDirectory() as temp, ExitStack() as cleanup:
            root = Path(temp)
            server = ChatServer(0, root / 'data')
            cleanup.callback(server.server_close)
            router = server.agent.router
            router.organizer.set_enabled(False)
            server.settings.save({'model': 'gpt-6.2-sol', 'reasoning_effort': 'xhigh'})
            echo = root / 'echo.py'
            echo.write_text('import json, sys\nLEGACY = True\n' + ECHO + """
for line in sys.stdin:
    message = json.loads(line)
    if 'id' in message:
        print(json.dumps(dict(reply(message), jsonrpc='2.0', id=message['id'])), flush=True)
""")
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            cleanup.callback(thread.join, 3)
            cleanup.callback(server.shutdown)
            with sync_playwright() as playwright:
                options = {'headless': True}
                if executable := browser_executable():
                    options['executable_path'] = executable
                browser = playwright.chromium.launch(**options)
                try:
                    page = browser.new_page(viewport={'width': 390, 'height': 844})
                    errors = []
                    page.on('pageerror', lambda error: errors.append(str(error)))
                    page.add_init_script("""
                        if (!localStorage.getItem('gpt-local.preferences.v1')) {
                          localStorage.setItem('gpt-local.preferences.v1', JSON.stringify({theme:'light'}));
                        }
                        Object.defineProperty(navigator.clipboard, 'writeText', {value: text => {
                          window.lastClipboard = text; return Promise.resolve();
                        }});
                    """)
                    requests = []
                    page.route('**/api/projects', lambda route: requests.append(route))
                    page.goto(server.origin, wait_until='domcontentloaded')
                    page.locator('#startup-state').wait_for()
                    self.assertTrue(page.locator('#send').is_disabled())
                    self.assertFalse(page.locator('#model-badge').is_visible())
                    page.wait_for_function("document.getElementById('model-badge').textContent.includes('gpt-6.2-sol')")
                    page.unroute('**/api/projects')
                    page.locator('#settings-dialog').wait_for()
                    self.assertEqual(page.locator('html').get_attribute('data-theme'), 'light')
                    self.assertIn('gpt-6.2-sol', page.locator('#model-badge').text_content())
                    def nav(section):
                        page.locator(f'[data-settings-page="{section}"]').click()

                    self.assertIn('키 저장 방식', page.locator('[data-settings-panel=keys]').inner_text())
                    nav('model')
                    page.locator('#model-manual').fill('gpt-6.1-sol')
                    page.locator('#save-key').click()
                    page.locator('#model-saved').get_by_text('저장됨', exact=True).wait_for()
                    page.locator('#model-provider-fact').get_by_text('OpenAI', exact=True).wait_for()
                    nav('display')
                    page.locator('#settings-theme').select_option('dark')
                    self.assertEqual(page.locator('html').get_attribute('data-theme'), 'dark')
                    self.assertTrue(page.evaluate('document.documentElement.scrollWidth <= innerWidth'))
                    self.assertTrue(page.locator('#settings-dialog').evaluate('el => el.scrollWidth <= el.clientWidth + 1'))

                    nav('integrations')
                    page.locator('#settings-mcp').click()
                    page.locator('#mcp-new').click()
                    self.assertFalse(page.locator('#mcp-trusted').is_checked())
                    page.locator('#mcp-name').fill('global-echo')
                    page.locator('#mcp-command').fill(sys.executable)
                    page.locator('#mcp-args').fill(str(echo))
                    page.locator('#mcp-trusted').check()
                    page.locator('#mcp-json').check()
                    self.assertIn('echo.py', page.locator('#mcp-config').input_value())
                    page.locator('#mcp-json').uncheck()
                    page.locator('#mcp-edit button[type=submit]').click()
                    card = page.locator('#mcp-settings [data-server=global-echo]')
                    card.get_by_role('button', name='연결 시험').click()
                    card.get_by_text('echo · Echo text').wait_for()
                    self.assertTrue(router.mcp.configuration('')['global-echo'][0]['trusted'])
                    page.locator('#settings-plugins').click()
                    page.locator('#plugin-settings').get_by_text('설치된 플러그인이 없습니다.').wait_for()
                    self.assertTrue(page.locator('#settings-dialog').is_visible())
                    self.assertFalse(page.locator('#agent-plugins').is_visible())
                    nav('policy')
                    page.locator('#policy-add-rule').click()
                    page.locator('#policy-settings').get_by_role('textbox', name='도구 패턴', exact=True).fill('git_push')
                    page.locator('#policy-settings').get_by_role('combobox', name='권한 결정').select_option('deny')
                    page.locator('#policy-check-executable').fill('python')
                    page.locator('#policy-check-args').fill('-m\nunittest')
                    page.locator('#policy-save').click()
                    page.locator('#policy-status').get_by_text('저장됨', exact=True).wait_for()
                    self.assertEqual(router.policy.global_rules()[0]['decision'], 'deny')
                    self.assertEqual(router.policy.execution()['check_command'], ['python', '-m', 'unittest'])
                    self.assertEqual(server.vault.all(), [])
                    self.assertEqual(router.projects.all(), [])
                    nav('display')
                    page.locator('#settings-theme').select_option('light')
                    self.assertEqual(page.locator('html').get_attribute('data-theme'), 'light')

                    chat_id, message_id, answer_id = (str(uuid4()) for _ in range(3))
                    raw_command_id = str(uuid4())
                    chat, _ = server.vault.save({'id': chat_id, 'title': '근거 확인', 'messages': [
                        {'id': message_id, 'role': 'user', 'content': 'Run check'},
                        {'id': answer_id, 'role': 'assistant', 'content': '', 'status': 'complete'},
                    ]})
                    project_id = router.projects.for_chat(None, chat_id)
                    run, _ = router.store.create(chat_id, answer_id, str(uuid4()), {
                        'model': chat['model'], 'reasoning_effort': 'default',
                    }, [], project_id)
                    evidence = router.evidence.save(run, 'fixture', 0, 'command',
                        '파일 변경 diff · ' + raw_command_id, {'tool': 'run_command', 'locator': 'stdout'}, 'hi')
                    answer = router.evidence.finish(run, [{'text': 'Check complete command_id=' + raw_command_id,
                        'kind': 'observed', 'evidence': [{'id': evidence['id'], 'quote': 'hi', 'historical': False}]}])
                    chat['messages'][-1]['content'] = answer['answer']
                    server.vault.save(chat)
                    router.store.transition(run['id'], 'completed')
                    page.goto(server.origin + '/?chat_id=' + chat_id)
                    page.locator('html[data-loading]').wait_for(state='detached')
                    if page.locator('#settings-dialog').is_visible():
                        page.locator('#close-settings').click()
                    assistant = page.locator('.message.assistant')
                    chip = assistant.locator('.evidence-chip')
                    self.assertEqual(chip.inner_text(), '[1]')
                    self.assertNotIn(raw_command_id, assistant.inner_text())
                    assistant.get_by_role('button', name='복사', exact=True).click()
                    copied = page.evaluate('window.lastClipboard')
                    self.assertIn('[1]', copied)
                    self.assertNotIn(raw_command_id, copied)
                    self.assertNotIn(evidence['id'], copied)
                    for theme in ('light', 'dark'):
                        self.assertEqual(page.locator('html').get_attribute('data-theme'), theme)
                        chip.click()
                        page.locator('.evidence-preview mark').get_by_text('hi', exact=True).wait_for()
                        if theme == 'light':
                            page.locator('#agent-close').click()
                            page.locator('#open-model-settings').click()
                            page.locator('#quick-model-full-settings').click()
                            nav('display')
                            page.locator('#settings-theme').select_option('dark')
                            page.locator('#close-settings').click()
                    self.assertIn('/api/evidence/', server.vault.get(chat_id)['messages'][-1]['content'])
                    page.locator('[data-workspace-area=project]').click()
                    page.locator('#agent-view-select').select_option('connections')
                    page.locator('[data-connection-view=mcp]').click()
                    inherited = page.locator('#agent-mcp [data-server=global-echo]')
                    inherited.get_by_text('상속됨', exact=False).wait_for()
                    self.assertEqual(inherited.get_by_role('button', name='서버 편집').count(), 0)
                    page.locator('#project-mcp-new').click()
                    page.locator('#project-mcp-name').fill('project-echo')
                    page.locator('#project-mcp-command').fill(sys.executable)
                    page.locator('#project-mcp-edit button[type=submit]').click()
                    page.locator('#agent-mcp [data-server=project-echo]').wait_for()
                    self.assertIn('project-echo', router.mcp.configuration(project_id))
                    self.assertNotIn('project-echo', router.mcp.configuration(''))
                    page.locator('#agent-mcp').get_by_role('button', name='전역 설정 열기').click()
                    page.locator('#mcp-settings [data-server=global-echo]').wait_for()
                    self.assertEqual(errors, [])
                finally:
                    browser.close()
