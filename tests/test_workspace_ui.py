"""Workspace approvals stay with the chat and resolve through the existing API."""
from contextlib import ExitStack
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Thread
import unittest
from uuid import uuid4

from agent.preview import packages
from app import ChatServer
from runtime_paths import browser_executable


class WorkspaceUITests(unittest.TestCase):
    def test_inline_approval_palette_and_project_assignment(self):
        packages()
        from playwright.sync_api import expect, sync_playwright

        with TemporaryDirectory() as temp, ExitStack() as cleanup:
            server = ChatServer(0, Path(temp))
            cleanup.callback(server.server_close)
            router = server.agent.router
            router.organizer.set_enabled(False)
            project = router.projects.create('Workspace fixture')
            destination = router.projects.create('Destination fixture')
            chat_id, answer_id, approval_id = (str(uuid4()) for _ in range(3))
            server.vault.save({'id':chat_id,'title':'워크스페이스','messages':[
                {'id':str(uuid4()),'role':'user','content':'확인하세요'},
                {'id':answer_id,'role':'assistant','content':'확인 중','status':'complete'},
            ]})
            router.projects.for_chat(project['id'], chat_id)
            run, _ = router.store.create(chat_id, answer_id, str(uuid4()), {'model':'mock','reasoning_effort':'default'}, [], project['id'])
            router.store.transition(run['id'], 'waiting_approval')
            args = '{"argv":["git","--version"]}'
            with router.store.connect() as db:
                db.execute("INSERT INTO approvals VALUES(?,?,?,?,?,?,?)",
                           (approval_id, run['id'], 'run_command', args, 'fixture', 'pending', run['created_at']))
            worker = Thread(target=server.serve_forever, daemon=True)
            worker.start()
            cleanup.callback(worker.join, 3)
            cleanup.callback(server.shutdown)
            with sync_playwright() as playwright:
                options = {'headless':True}
                if executable := browser_executable():
                    options['executable_path'] = executable
                browser = playwright.chromium.launch(**options)
                try:
                    page = browser.new_page(viewport={'width':1280,'height':850})
                    def status(route):
                        response = route.fetch()
                        route.fulfill(response=response, json=dict(response.json(), configured=True))
                    page.route('**/api/status', status)
                    page.route('**/api/models', lambda route: route.fulfill(json={'models':[]}))
                    page.goto(server.origin + '/?chat_id=' + chat_id)
                    card = page.locator('.agent-work-progress [data-approval]')
                    expect(card).to_contain_text('git --version')
                    expect(page.locator('#agent-panel')).to_be_hidden()
                    page.locator('#agent-open').click()
                    page.evaluate('window.GPTWorkspace.selectTab("changes")')
                    expect(page.locator('#agent-changes')).to_be_visible()
                    card.get_by_role('button', name='이번만 허용').click()
                    expect(card).to_have_count(0)
                    expect(page.locator('#agent-changes')).to_be_visible()
                    with router.store.connect() as db:
                        self.assertEqual(db.execute('SELECT status FROM approvals WHERE id=?',(approval_id,)).fetchone()[0], 'approved')
                    self.assertTrue(any(event['type']=='approval.resolved' for event in router.store.events(run['id'])))
                    page.evaluate('window.GPTWorkspace.selectTab("preview")')
                    expect(page.locator('#preview-frame')).to_be_hidden()
                    expect(page.locator('#preview-start')).to_be_disabled()
                    page.locator('#agent-preview .workspace-guide button').first.click()
                    prompt = page.locator('#prompt')
                    expect(prompt).to_have_value('간단한 HTML 페이지를 만들어 미리보기로 열어 줘.')
                    prompt.fill('/')
                    expect(page.get_by_role('option', name='/diff', exact=False)).to_be_visible()
                    prompt.press('ArrowDown')
                    prompt.press('Enter')
                    expect(prompt).to_have_value('프로젝트의 테스트를 실행하고 실패가 있으면 원인을 설명해 줘.')
                    expect(page.get_by_role('listbox',name='명령과 기능')).to_be_hidden()
                    router.store.transition(run['id'], 'completed')
                    page.locator('#chat-project').click()
                    page.locator('#project-move-target').select_option(destination['id'])
                    page.locator('#project-move-form button[type=submit]').click()
                    expect(page.locator('#project-move-dialog')).to_be_hidden()
                    expect(page.locator('#chat-project')).to_have_text('Destination fixture')
                    self.assertEqual(router.projects.assignments()[chat_id], destination['id'])
                    self.assertEqual(server.vault.get(chat_id)['messages'][-1]['content'], '확인 중')
                    page.locator('#agent-new-project').click()
                    expect(page.locator('#project-settings')).to_be_visible()
                    self.assertEqual(page.locator('#project-folder-method').input_value(), 'new')
                    page.locator('#project-folder-method').select_option('existing')
                    expect(page.locator('#project-root')).to_be_visible()
                    page.locator('#project-form-close').click()
                    page.locator('#project-create').click()
                    expect(page.locator('#project-settings')).to_be_visible()
                    expect(page.locator('#project-root')).to_be_hidden()


                finally:
                    router.store.transition(run['id'], 'completed')
                    browser.close()
