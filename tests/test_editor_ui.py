"""Exercise the self-hosted file editor across themes and viewport widths."""
from contextlib import ExitStack
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Thread
import unittest

from agent.preview import packages
from app import ChatServer
from runtime_paths import browser_executable


class EditorUITests(unittest.TestCase):
    def test_code_editor_conflict_diagnostics_and_safe_read_only_view(self):
        packages()
        from playwright.sync_api import sync_playwright, expect

        with TemporaryDirectory() as temp, ExitStack() as cleanup:
            server = ChatServer(0, Path(temp))
            cleanup.callback(server.server_close)
            router = server.agent.router
            router.organizer.set_enabled(False)
            project = router.projects.create('Editor fixture')['id']
            fixtures = {'fixture.py':'def greet():\n    return "hello"\n\nprint(greet())\n',
                        'bad.json':'{\n  "name": }\n', 'client.ts':'const count: number = 1;\n',
                        'partial.py':'value = 1\n' * 2050, 'secret.txt':'sk-proj-'+'a'*30}
            for name,content in fixtures.items():
                router.files.write(project,name,content)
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
                    for width in (1440,390):
                        for theme in ('light','dark'):
                            with self.subTest(width=width,theme=theme):
                                self.exercise(browser,server,project,width,theme,expect)
                finally:
                    browser.close()

    def exercise(self,browser,server,project,width,theme,expect):
        page = browser.new_page(viewport={'width':width,'height':900})
        router = server.agent.router
        current = router.files.read(project,'fixture.py')
        router.files.write(project,'fixture.py','def greet():\n    return "hello"\n\nprint(greet())\n',current['content_hash'])
        file = page.locator('#agent-editor .cm-content')
        errors = []
        requests = []
        loaded_prettier = []
        remote_formats = []
        captures = os.environ.get('GPT_EDITOR_SCREENSHOTS')

        def shot(label):
            if captures:
                directory = Path(captures)
                directory.mkdir(parents=True,exist_ok=True)
                page.screenshot(path=str(directory/f'{width}-{theme}-{label}.png'),animations='disabled')

        def status(route):
            response = route.fetch()
            route.fulfill(response=response,json=dict(response.json(),configured=True))

        def open_file(name, discard=False):
            page.locator('#agent-file-tree').get_by_role('button',name=name,exact=True).click()
            if discard:
                expect(page.locator('#confirm-dialog')).to_be_visible()
                page.locator('#confirm-dialog').get_by_role('button',name='변경 버리고 열기').click()
            expect(page.locator('#agent-file-name')).to_have_text(name)
            expect(file).to_be_visible()

        page.on('pageerror',lambda error: errors.append(str(error)))
        page.on('console',lambda message: errors.append(message.text)
                if message.type=='error' and 'content security policy' in message.text.lower() else None)
        def track(request):
            if request.method=='POST' and request.url.endswith('/api/files/write'):
                requests.append(request.post_data_json)
            if request.url.endswith('/static/vendor/prettier.js'):
                loaded_prettier.append(request.url)
            if request.url.endswith('/api/files/editor/format'):
                remote_formats.append(request.url)
        page.on('request',track)
        page.add_init_script('''window.policyViolations=[];
          document.addEventListener("securitypolicyviolation", event=>window.policyViolations.push(event.effectiveDirective));
          localStorage.setItem("gpt-local.preferences.v1",'''+json.dumps(json.dumps({'theme':theme}))+''');''')
        page.route('**/api/status',status)
        page.route('**/api/models',lambda route: route.fulfill(json={'models':[]}))
        try:
            response = page.goto(server.origin)
            self.assertIn("default-src 'none'; script-src 'self';",response.headers['content-security-policy'])
            self.assertNotIn('worker-src',response.headers['content-security-policy'])
            page.evaluate('''async id => {
                await window.GPTProjects.ready;
                window.GPTWorkspace.setViewProject(id);
                window.GPTWorkspace.open(true,false);
                await window.GPTWorkspace.selectTab("files");
            }''',project)
            open_file('fixture.py')
            expect(page.locator('#agent-editor-language')).to_have_text('Python')
            expect(page.locator('.gpt-cm-keyword').first).to_be_visible()
            expect(page.locator('.cm-lineNumbers')).to_be_visible()
            expect(page.locator('#agent-editor-checkers')).to_contain_text('Python compile')
            self.assertTrue(page.locator('#agent-panel').evaluate('el => el.scrollWidth <= el.clientWidth + 1'))
            page.locator('#agent-editor-search').click()
            expect(page.locator('.cm-search')).to_be_visible()
            page.locator('.cm-search button[name=close]').click()

            file.fill('def broken(:\n    return 1\n')
            expect(page.locator('#agent-editor-dirty')).to_be_visible()
            expect(page.locator('.cm-lint-marker-error').first).to_be_visible()
            expect(page.locator('#agent-editor-problems')).to_contain_text('오류')
            page.locator('.editor-problems').scroll_into_view_if_needed()
            shot('diagnostics')
            page.locator('#agent-close').click()
            expect(page.locator('#confirm-dialog')).to_be_visible()
            page.locator('#confirm-cancel').click()
            expect(page.locator('#agent-panel')).to_be_visible()

            old = router.files.read(project,'fixture.py')
            file.fill('def corrected():\n    return 7\n')
            file.press('ControlOrMeta+s')
            expect(page.locator('#agent-editor-status')).to_have_text('저장됨')
            self.assertEqual(requests[-1]['expected_hash'],old['content_hash'])
            current=router.files.read(project,'fixture.py')
            self.assertIn('return 7',current['content'])
            router.files.write(project,'fixture.py','disk_change = 8\n',current['content_hash'])
            file.fill('draft_change = 9\n')
            page.locator('#agent-save-file').click()
            expect(page.locator('#editor-diff-dialog')).to_be_visible()
            expect(page.locator('#editor-diff')).to_contain_text('-disk_change = 8')
            expect(page.locator('#editor-diff')).to_contain_text('+draft_change = 9')
            shot('conflict')
            page.locator('#editor-diff-dialog').get_by_role('button',name='계속 편집').click()
            expect(file).to_contain_text('draft_change')
            self.assertEqual(router.files.read(project,'fixture.py')['content'],'disk_change = 8\n')
            open_file('bad.json',discard=True)
            expect(page.locator('#agent-editor-language')).to_have_text('JSON')
            expect(page.locator('#agent-editor-checkers')).to_contain_text('JSON parse')
            expect(page.locator('.cm-lint-marker-error').first).to_be_visible()

            open_file('client.ts')
            expect(page.locator('#agent-editor-language')).to_have_text('TypeScript')
            file.fill('const count: number=2;\n')
            self.assertEqual(loaded_prettier,[])
            page.locator('#agent-editor-format').click()
            expect(page.locator('#editor-diff-dialog')).to_be_visible()
            expect(page.locator('#editor-diff')).to_contain_text('+const count: number = 2;')
            expect(file).to_contain_text('number=2')
            shot('format-preview')
            page.locator('#editor-diff-dialog').get_by_role('button',name='계속 편집').click()
            expect(file).to_contain_text('number=2')
            page.locator('#agent-editor-format').click()
            page.locator('#editor-diff-dialog').get_by_role('button',name='정리 적용').click()
            expect(file).to_contain_text('number = 2')
            self.assertIn('= 1',router.files.read(project,'client.ts')['content'])
            self.assertEqual(len(loaded_prettier),1)
            self.assertEqual(remote_formats,[])

            open_file('partial.py',discard=True)
            expect(page.locator('#agent-editor-status')).to_contain_text('일부만')
            self.assertNotEqual(file.get_attribute('contenteditable'),'true')
            expect(page.locator('#agent-save-file')).to_be_disabled()
            expect(page.locator('#agent-editor-format')).to_be_disabled()
            open_file('secret.txt')
            expect(page.locator('#agent-editor-status')).to_contain_text('비밀값')
            expect(page.locator('#agent-editor-language')).to_have_text('일반 텍스트')
            expect(page.locator('#agent-save-file')).to_be_disabled()
            self.assertEqual(page.evaluate('window.policyViolations'),[])
            self.assertEqual(errors,[])
        finally:
            page.close()
