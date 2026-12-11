"""Exercise the PR view in Chromium at desktop and mobile widths."""
from contextlib import ExitStack
import os
import subprocess
from pathlib import Path
from tempfile import TemporaryDirectory
import threading
from urllib.parse import parse_qs, urlsplit
import unittest

from agent.preview import packages
from app import ChatServer
from runtime_paths import browser_executable


class PullRequestUITests(unittest.TestCase):
    def test_desktop_mobile_themes_and_explicit_merge_confirmation(self):
        packages()
        from playwright.sync_api import expect, sync_playwright

        with TemporaryDirectory() as temp, ExitStack() as cleanup:
            server = ChatServer(0, Path(temp))
            cleanup.callback(server.server_close)
            server.agent.router.organizer.set_enabled(False)
            demo = server.agent.router.projects.create('PR fixture')
            subprocess.run(['git','init','-b','topic',demo['root']],check=True,capture_output=True)
            subprocess.run(['git','-C',demo['root'],'remote','add','origin','https://github.com/owner/repo.git'],check=True)

            worker = threading.Thread(target=server.serve_forever, daemon=True)
            worker.start()
            cleanup.callback(worker.join, 3)
            cleanup.callback(server.shutdown)
            row = {'number':8,'title':'Improve formatter','state':'open','body':'Keep formatting consistent.',
                   'head':{'sha':'a'*40,'ref':'topic'},'base':{'ref':'main'}}
            with sync_playwright() as playwright:
                options = {'headless':True}
                if executable := browser_executable():
                    options['executable_path'] = executable
                browser = playwright.chromium.launch(**options)
                try:
                    for width in (1440,390):
                        for theme in ('light','dark'):
                            with self.subTest(width=width,theme=theme):
                                self.exercise(browser, server, demo, row, width, theme, expect)
                finally:
                    browser.close()

    def exercise(self, browser, server, demo, row, width, theme, expect):
        page = browser.new_page(viewport={'width':width,'height':900})
        writes = []
        def route_pr(route):
            request = route.request
            if request.method == 'POST':
                body = request.post_data_json
                writes.append(body)
                route.fulfill(json={'data':{'merged':True}} if body.get('approval') else {'approval':'a'*32})
                return
            params = parse_qs(urlsplit(request.url).query)
            view = params.get('view',['list'])[0]
            if view == 'list':
                route.fulfill(json={'repo':'owner/repo','branch':'topic','prs':[row]})
            else:
                route.fulfill(json={'repo':'owner/repo','pr':row,'checks':{'checks':{
                    'check_runs':[{'name':'unit tests','conclusion':'success'}]}},
                    'reviews':{'data':[{'user':{'login':'reviewer'},'state':'APPROVED','body':'Looks good'}]},
                    'comments':{'data':[{'user':{'login':'maintainer'},'body':'Thanks'}]},
                    'files':{'data':[{'filename':'formatter.py','additions':1,'deletions':0,'patch':'+format(text)'}]},
                    'errors':{}})
        try:
            page.route('**/api/github/pr*',route_pr)
            def status(route):
                response = route.fetch()
                route.fulfill(response=response, json=dict(response.json(), configured=True))
            page.route('**/api/status', status)
            page.route('**/api/models', lambda route: route.fulfill(json={'models':[]}))
            page.add_init_script(f'''localStorage.setItem("gpt-local.preferences.v1", '{{"theme":"{theme}"}}');''')
            page.goto(server.origin)
            expect(page.locator("#settings-dialog")).to_be_hidden()
            page.evaluate('async id => { await window.GPTAgent.ready; window.GPTWorkspace.setViewProject(id); window.GPTWorkspace.open(true, false); window.GPTWorkspace.selectTab("git"); }',demo['id'])
            page.locator('#agent-git').get_by_role('button',name='PR',exact=True).click()
            page.get_by_role('button',name='#8 Improve formatter').click()
            expect(page.locator('#pr-detail')).to_contain_text('+format(text)')
            expect(page.locator('#pr-detail')).to_contain_text('Looks good')
            expect(page.locator('html')).to_have_attribute('data-theme',theme)
            folder = os.environ.get('GPT_PR_SCREENSHOTS')
            if folder:
                path = Path(folder);path.mkdir(parents=True,exist_ok=True)
                page.screenshot(path=str(path/f'{width}-{theme}-pr.png'))
            page.locator('#pr-detail').get_by_role('combobox',name='병합 방식').select_option('squash')
            page.locator('#pr-detail').get_by_role('button',name='병합',exact=True).click()
            dialog = page.locator('#confirm-dialog')
            expect(dialog).to_be_visible()
            self.assertEqual(len(writes),1)
            dialog.get_by_role('button',name='병합',exact=True).click()
            page.wait_for_function('!document.getElementById("confirm-dialog").open')
            expect(page.locator('#pr-detail')).to_be_hidden()
            self.assertEqual(writes[1]['expected_head'],'a'*40)
            self.assertEqual(writes[1]['method'],'squash')
            self.assertEqual(writes[1]['approval'],'a'*32)
        finally:
            page.close()
