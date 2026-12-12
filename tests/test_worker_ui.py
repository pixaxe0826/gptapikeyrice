"""Exercise the worker controls against a disposable GPT Local server."""
from contextlib import ExitStack
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event, Thread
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

            manager.router.files.write(project['id'],'notes.txt','Worker evidence fixture.')
            finish_worker, read_complete = Event(), Event()
            cleanup.callback(finish_worker.set)

            def generate(history, config, tools, *unused, purpose):
                if purpose == 'subagent':
                    if not any(item.get('type')=='function_call_output' for item in history):
                        return response(config['model'],'read_file',{'path':'notes.txt','offset':1,'limit':20})
                    read_complete.set()
                    if not finish_worker.wait(25):
                        raise RuntimeError('The browser did not open the running worker.')
                    return response(config['model'], 'report_result', report())
                if any(str(item.get('content', '')).startswith('[Harness worker batch.') for item in history):
                    return response(config['model'], text='Integrated. See src/black/__init__.py:1089. This remains __bold__.')
                return response(config['model'], 'spawn_tasks', {'tasks':[contract(seconds=45)]})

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
                self.assertTrue(read_complete.wait(5))
                toggle = card.get_by_role('button', name='계약·결과·기록')
                toggle.click()
                expect(card.locator('.worker-detail')).to_contain_text('Read notes.txt.')
                expect(card.get_by_role('button', name='하위 작업 중단')).to_be_visible()
                card.locator('.worker-detail').get_by_role('button',name='notes.txt',exact=True).click()
                expect(page.locator('.evidence-preview')).to_contain_text('Worker evidence fixture.')
                expect(page.locator('#verification-start')).to_be_disabled()
                page.get_by_role('button',name='작업 공간 닫기').click()
                finish_worker.set()
                expect(card.locator('.worker-detail')).to_contain_text('Reviewed notes.', timeout=10000)
                expect(page.locator('.message-content code').get_by_text('src/black/__init__.py',exact=True)).to_be_visible()
                expect(page.locator('.message-content strong').get_by_text('bold',exact=True)).to_be_visible()
                expect(toggle).to_have_attribute('aria-expanded','true')
                expect(card.get_by_role('button', name='하위 작업 중단')).to_be_hidden()
                expect(card).to_contain_text('완료')
                page.locator('#settings').click()
                page.locator('[data-settings-page="workers"]').click()
                concurrency = page.locator('#worker-concurrency')
                expect(concurrency).to_have_value('4')
                concurrency.fill('2')
                page.locator('#worker-settings-form button[type=submit]').click()
                expect(page.locator('#worker-settings-status')).to_have_text('저장됨')
                page.locator('#close-settings').click()
                expect(page.locator('#use-subagents')).to_be_visible()
