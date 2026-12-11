"""Exercise the worker controls against a disposable GPT Local server."""
from contextlib import ExitStack
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Thread
from unittest import TestCase

from agent.preview import packages
from app import ChatServer
from runtime_paths import browser_executable
from test_workers import contract, report, response


class WorkerUITests(TestCase):
    def test_settings_and_worker_contract_in_chat(self):
        packages()
        from playwright.sync_api import expect, sync_playwright

        with TemporaryDirectory() as temporary, ExitStack() as cleanup:
            server = ChatServer(0, Path(temporary))
            cleanup.callback(server.server_close)
            manager = server.agent
            manager.router.organizer.set_enabled(False)
            project = manager.router.projects.create('Worker UI fixture')

            def generate(history, config, tools, *unused, purpose):
                if purpose == 'subagent':
                    return response(config['model'], 'report_result', report())
                if any(str(item.get('content', '')).startswith('[Harness worker batch.') for item in history):
                    return response(config['model'], text='Integrated.')
                return response(config['model'], 'spawn_tasks', {'tasks':[contract()]})

            manager.transport.generate = generate
            result = manager.create_headless({'project':project['id'],'prompt':'Review fixture',
                                              'worker_options':{'enabled':True}})
            http = Thread(target=server.serve_forever, daemon=True)
            http.start()
            cleanup.callback(http.join, 3)
            cleanup.callback(server.shutdown)
            with sync_playwright() as playwright, ExitStack() as browser_cleanup:
                options = {'headless':True}
                if executable := browser_executable():
                    options['executable_path'] = executable
                browser = playwright.chromium.launch(**options)
                browser_cleanup.callback(browser.close)
                page = browser.new_page(viewport={'width':1280,'height':850})
                def status(route):
                    reply = route.fetch()
                    route.fulfill(response=reply, json=dict(reply.json(), configured=True))
                page.route('**/api/status', status)
                page.route('**/api/models', lambda route: route.fulfill(json={'models':[]}))
                page.goto(server.origin+'/?chat_id='+result['chat_id'])
                card = page.locator('.worker-entry')
                expect(card).to_contain_text('Reviewer')
                card.get_by_role('button', name='계약·결과·기록').click()
                expect(card.locator('.worker-detail')).to_contain_text('Read notes.txt.')
                expect(card.locator('.worker-detail')).to_contain_text('Reviewed notes.')
                page.locator('#settings').click()
                page.locator('[data-settings-page="workers"]').click()
                concurrency = page.locator('#worker-concurrency')
                expect(concurrency).to_have_value('4')
                concurrency.fill('2')
                page.locator('#worker-settings-form button[type=submit]').click()
                expect(page.locator('#worker-settings-status')).to_have_text('저장됨')
                page.locator('#close-settings').click()
                expect(page.locator('#use-subagents')).to_be_visible()
