"""Exercise project home scrolling and chat width in Chromium."""
from contextlib import ExitStack
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Thread
import unittest
from uuid import uuid4

from agent.preview import packages
from app import ChatServer
from runtime_paths import browser_executable


class ChatLayoutUITests(unittest.TestCase):
    def test_project_home_and_chat_layout(self):
        packages()
        from playwright.sync_api import expect, sync_playwright

        with TemporaryDirectory() as temp, ExitStack() as cleanup:
            server = ChatServer(0, Path(temp))
            cleanup.callback(server.server_close)
            router = server.agent.router
            router.organizer.set_enabled(False)
            project = router.projects.create('Layout fixture')
            for number in range(1, 33):
                chat_id = str(uuid4())
                server.vault.save({'id': chat_id, 'title': f'Layout chat {number:02}', 'messages': [
                    {'id': str(uuid4()), 'role': 'user', 'content': 'How should this section be laid out?'},
                    {'id': str(uuid4()), 'role': 'assistant', 'status': 'complete',
                     'content': 'Keep the reading column centered as the workspace panel changes width.'},
                ]})
                router.projects.for_chat(project['id'], chat_id)
            worker = Thread(target=server.serve_forever, daemon=True)
            worker.start()
            cleanup.callback(worker.join, 3)
            cleanup.callback(server.shutdown)

            with sync_playwright() as playwright:
                options = {'headless': True}
                if executable := browser_executable():
                    options['executable_path'] = executable
                browser = playwright.chromium.launch(**options)
                try:
                    for width in (1440, 1920, 390):
                        for theme in ('light', 'dark'):
                            with self.subTest(width=width, theme=theme):
                                self.exercise(browser, server.origin, project['id'], width, theme, expect)
                finally:
                    browser.close()

    def exercise(self, browser, origin, project_id, width, theme, expect):
        height = 844 if width == 390 else 1000
        capture_dir = os.environ.get('GPT_CHAT_LAYOUT_SCREENSHOTS')
        page = browser.new_page(viewport={'width': width, 'height': height})
        page.add_init_script(f"localStorage.setItem('gpt-local.preferences.v1', JSON.stringify({json.dumps({'theme': theme})}))")

        def configured_status(route):
            response = route.fetch()
            route.fulfill(response=response, json=dict(response.json(), configured=True))

        page.route('**/api/status', configured_status)
        page.route('**/api/models', lambda route: route.fulfill(json={'models': []}))

        def screenshot(label):
            if capture_dir:
                directory = Path(capture_dir)
                directory.mkdir(parents=True, exist_ok=True)
                page.screenshot(path=str(directory / f'{width}-{theme}-{label}.png'), animations='disabled')

        def select_project():
            if width == 390:
                page.locator('#menu').click()
            page.locator(f'.project-nav-row[data-project-id="{project_id}"]').click()
            expect(page.locator('#project-home')).to_be_visible()

        def check_width(column, container):
            box = page.locator(column).bounding_box()
            area = page.locator(container)
            available = area.evaluate('(node) => node.clientWidth')
            self.assertAlmostEqual(box['width'], min(880, available), delta=1)
            self.assertAlmostEqual(box['x'] + box['width'] / 2, area.bounding_box()['x'] + available / 2, delta=1)

        try:
            page.goto(origin)
            expect(page.locator('html')).to_have_attribute('data-theme', theme)
            scroll = page.locator('#scroll-area')
            composer = page.locator('.composer-area')
            panel = page.locator('#agent-panel')
            chats = page.locator('.project-home-chat')
            expect(page.locator('#welcome')).to_be_visible()
            self.assertEqual(scroll.evaluate('(node) => getComputedStyle(node).overflowY'), 'visible')

            states = ('closed', 'open', 'resized') if width > 390 else ('closed',)
            for state in states:
                if state == 'open':
                    page.locator('#agent-open').click()
                    expect(panel).to_be_visible()
                if state == 'resized':
                    grip = page.locator('#agent-resize')
                    grip.press('End')
                    expect(grip).to_have_attribute('aria-valuenow', str(min(720, width - 745)))
                select_project()
                expect(chats).to_have_count(32)
                screenshot(f'{state}-project-home')
                with self.subTest(state=state, view='project home'):
                    self.assertEqual(scroll.evaluate('(node) => getComputedStyle(node).overflowY'), 'auto')
                    self.assertGreater(scroll.evaluate('(node) => node.scrollHeight - node.clientHeight'), 0)
                    expect(composer).to_be_in_viewport(ratio=1)
                    bottom = composer.bounding_box()['y']
                    scroll.hover()
                    page.mouse.wheel(0, 3000)
                    expect(chats.last).to_be_in_viewport(ratio=1)
                    self.assertGreater(scroll.evaluate('(node) => node.scrollTop'), 0)
                    self.assertEqual(composer.bounding_box()['y'], bottom)
                    screenshot(f'{state}-project-bottom')

                chats.first.click()
                expect(page.locator('#messages .message')).to_have_count(2)
                if state == 'closed' and theme == 'light':
                    mode = page.locator('#run-mode')
                    for value in ('plan', 'act', 'plan'):
                        with page.expect_response('**/api/chats/save') as saving:
                            mode.select_option(value)
                        self.assertEqual(saving.value.json()['chat']['run_mode'], value)
                        expect(mode).to_be_enabled()
                        expect(mode).to_have_value(value)
                        expect(page.locator('#messages .message')).to_have_count(2)
                screenshot(f'{state}-chat')
                with self.subTest(state=state, view='chat'):
                    check_width('#messages', '#scroll-area')
                    check_width('.composer-area', '.main')

            if width == 390:
                page.locator('#agent-open').click()
                expect(panel).to_be_visible()
                expect(page.locator('#agent-resize')).to_be_hidden()
                self.assertEqual(panel.bounding_box()['width'], width)
                screenshot('open-chat')
                page.locator('#agent-close').click()
                expect(panel).to_be_hidden()
                check_width('.composer-area', '.main')
        finally:
            page.close()
