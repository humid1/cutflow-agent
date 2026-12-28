"""Check project request recovery after a committed response is lost."""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / 'apps' / 'api'))
sys.path.insert(0, str(ROOT))
from auth_store import AuthStore
from instance_identity import bind, components
from local_jobs import LocalJobs
from local_revisions import LocalRevisions
from local_uploads import LocalUploads
from h5_deep_link_smoke import free_port, port_free, stop_test_process, wait_http


def main() -> int:
    from playwright.sync_api import expect, sync_playwright

    if not port_free(8000):
        raise SystemExit('API port 8000 is already in use; stop the existing service first.')
    python = ROOT / '.venv' / 'Scripts' / 'python.exe'
    if not python.is_file():
        python = Path(sys.executable)
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        artifacts = root / 'artifacts'
        artifacts.mkdir()
        projects = LocalRevisions(root / 'projects.sqlite')
        jobs = LocalJobs(root / 'jobs.sqlite')
        uploads = LocalUploads(root / 'uploads')
        auth = AuthStore(root / 'auth.sqlite')
        owner_a, owner_b = auth.create_account(), auth.create_account()
        instance = bind(components(projects.database, jobs.database, uploads.root, artifacts, auth.database))
        env = {key: value for key, value in os.environ.items()
               if not key.startswith('CUTFLOW_') and key != 'PYTHONPATH'}
        env.update({'CUTFLOW_LOCAL_DB': str(projects.database), 'CUTFLOW_JOBS_DB': str(jobs.database),
                    'CUTFLOW_UPLOAD_DIR': str(uploads.root), 'CUTFLOW_ARTIFACT_DIR': str(artifacts),
                    'CUTFLOW_AUTH_DB': str(auth.database), 'CUTFLOW_INSTANCE_ID': instance})
        vite_port = free_port()
        base = f'http://127.0.0.1:{vite_port}'
        logs = [(root / name).open('w', encoding='utf-8') for name in ('api.log', 'vite.log')]
        api = subprocess.Popen([str(python), '-m', 'uvicorn', 'apps.api.main:app', '--host', '127.0.0.1',
                                '--port', '8000', '--log-level', 'warning'], cwd=ROOT, env=env,
                               stdout=logs[0], stderr=subprocess.STDOUT)
        vite = subprocess.Popen([shutil.which('node') or 'node', str(ROOT / 'apps/h5/node_modules/vite/bin/vite.js'),
                                 '--host', '127.0.0.1', '--port', str(vite_port), '--strictPort'],
                                cwd=ROOT / 'apps/h5', env=env, stdout=logs[1], stderr=subprocess.STDOUT)
        try:
            wait_http('http://127.0.0.1:8000/health', api)
            wait_http(base + '/', vite)
            with sync_playwright() as playwright:
                browser = playwright.chromium.launch(headless=True)
                context = browser.new_context(viewport={'width': 390, 'height': 844})
                page = context.new_page()
                errors = []
                page.on('pageerror', lambda error: errors.append(str(error)))
                accept_dialog = [True]
                page.on('dialog', lambda dialog: dialog.accept() if accept_dialog[0] else dialog.dismiss())
                page.goto(base + '/', wait_until='domcontentloaded')
                def login(tab, owner):
                    tab.locator('#invitation').fill(auth.issue_invitation(owner))
                    tab.get_by_role('button', name='登录', exact=True).click()
                    tab.locator('#topic').wait_for(timeout=15000)
                def panel():
                    return page.locator('section').filter(has=page.get_by_role('heading', name='项目操作结果核对'))
                def item(label):
                    return panel().locator('li').filter(has=page.get_by_text(label, exact=True))
                def records():
                    raw = page.evaluate('(key) => sessionStorage.getItem(key)',
                                        'cutflow.pending-project-requests.v1:' + owner_a)
                    return json.loads(raw) if raw else []
                def lose_after_commit(pattern, expected):
                    captured = []
                    def handler(route):
                        if route.request.method != 'POST':
                            route.continue_()
                            return
                        upstream = route.fetch()
                        assert upstream.status == expected, upstream.status
                        captured.append(upstream.json())
                        route.fulfill(status=503, content_type='application/json', body='{"detail":"lost"}')
                    page.route(pattern, handler)
                    return captured, handler
                def reload_page():
                    page.reload(wait_until='domcontentloaded')
                    page.locator('#topic').wait_for(timeout=15000)
                def check_and_dismiss(label, expected):
                    row = item(label)
                    row.get_by_role('button', name='核对结果').click()
                    row.get_by_text(expected, exact=False).wait_for(timeout=15000)
                    row.get_by_role('button', name='移除线索').click()

                login(page, owner_a)
                page.locator('#topic').fill('恢复演练')
                page.locator('#transcript').fill('0-45 恢复演练需要核验的原文。')
                page.locator('#keyword').fill('绝不存在的词语')
                search = page.get_by_role('button', name='查找候选片段')
                search.focus()
                page.keyboard.press('Enter')
                result_status = page.locator('section.result [role=status][aria-atomic=true]')
                expect(result_status).to_have_text('暂未找到候选片段，可以调整条件或从原文手选。')
                manual = page.get_by_role('button', name='从原文手选')
                manual.focus()
                page.keyboard.press('Enter')
                heading = page.get_by_role('heading', name='调整片段')
                expect(heading).to_be_focused()
                page.keyboard.press('Tab')
                expect(page.locator('#first')).to_be_focused()
                page.locator('#caption-s1').fill('修改后的字幕')
                accept_dialog[0] = False
                manual.focus()
                page.keyboard.press('Enter')
                expect(manual).to_be_focused()
                expect(page.locator('#caption-s1')).to_have_value('修改后的字幕')
                accept_dialog[0] = True
                page.keyboard.press('Enter')
                expect(heading).to_be_focused()
                expect(page.locator('#caption-s1')).to_have_value('恢复演练需要核验的原文。')
                manual.focus()
                page.keyboard.press('Enter')
                expect(heading).to_be_focused()
                page.locator('#keyword').fill('')
                expect(result_status).to_be_empty()
                page.get_by_role('button', name='查找候选片段').click()
                expect(result_status).to_contain_text('个候选片段')
                candidate = page.get_by_role('button', name='审阅这段').first
                candidate.focus()
                page.keyboard.press('Enter')
                expect(heading).to_be_focused()
                page.get_by_role('button', name='从原文手选').click()
                captured, handler = lose_after_commit('**/api/local/projects', 201)
                page.get_by_role('button', name='创建本地项目').click()
                page.get_by_text('创建结果未知', exact=False).wait_for(timeout=15000)
                page.unroute('**/api/local/projects', handler)
                project_id, intent = captured[0]['id'], captured[0]['intentId']
                saved = records()
                assert len(saved) == 1 and saved[0]['kind'] == 'create'
                assert set(saved[0]) == {'kind', 'key'} and '恢复演练' not in json.dumps(saved, ensure_ascii=False)
                reload_page()
                page.locator('#topic').fill('恢复演练')
                page.locator('#transcript').fill('0-45 恢复演练需要核验的原文。')
                page.get_by_role('button', name='查找候选片段').click()
                page.get_by_role('button', name='从原文手选').click()
                page.get_by_role('button', name='创建本地项目').click()
                page.get_by_text('仍有未确认的创建请求', exact=False).wait_for(timeout=15000)
                row = item('创建项目')
                row.get_by_role('button', name='核对结果').click()
                row.get_by_text('该请求已提交', exact=False).wait_for(timeout=15000)
                row.get_by_role('button', name='读取当前项目').click()
                page.get_by_text('当前目标尚无保存版本', exact=False).wait_for(timeout=15000)
                row.get_by_role('button', name='移除线索').click()

                save_pattern = f'**/api/local/projects/{project_id}/revisions'
                captured, handler = lose_after_commit(save_pattern, 200)
                page.get_by_role('button', name='保存片段', exact=True).click()
                page.get_by_text('保存结果未知', exact=False).wait_for(timeout=15000)
                page.unroute(save_pattern, handler)
                assert captured[0]['revision'] == 1
                assert records()[0]['kind'] == 'save' and records()[0]['projectId'] == project_id
                reload_page()
                check_and_dismiss('保存片段', '生成第 1 版')

                # Make a second version so the restore UI has a real target.
                projects.save(project_id, intent, 1, 's1', 's1', [], 'cover',
                              request_key='setup-second', owner_id=owner_a)
                reload_page()
                page.get_by_text('已恢复第 2 版', exact=False).wait_for(timeout=15000)
                page.get_by_text('版本历史', exact=True).click()
                page.locator('#history-revision').select_option('1')
                restore_pattern = f'**/api/local/projects/{project_id}/revisions/restore'
                captured, handler = lose_after_commit(restore_pattern, 200)
                page.get_by_role('button', name='还原为新版本').click()
                page.get_by_text('还原结果未知', exact=False).wait_for(timeout=15000)
                page.unroute(restore_pattern, handler)
                assert captured[0]['revision'] == 3
                reload_page()
                check_and_dismiss('还原版本', '生成第 3 版')

                page.get_by_role('button', name='更改项目目标').click()
                def unload_blocked():
                    return page.evaluate("() => { const event = new Event('beforeunload', {cancelable: true}); window.dispatchEvent(event); return event.defaultPrevented }")
                assert not unload_blocked(), 'unchanged intent should not block leaving'
                original_topic = page.locator('#intent-topic').input_value()
                original_keyword = page.locator('#intent-keyword').input_value()
                original_duration = page.locator('#intent-duration').input_value()
                page.locator('#intent-keyword').fill('新的必含词')
                assert unload_blocked(), 'changed keyword must warn before leaving'
                page.locator('#intent-keyword').fill(original_keyword)
                page.locator('#intent-duration').select_option('60' if original_duration != '60' else '30')
                assert unload_blocked(), 'changed duration must warn before leaving'
                page.locator('#intent-duration').select_option(original_duration)
                assert not unload_blocked(), 'reverted intent should not block leaving'
                page.locator('#intent-topic').fill('尚未提交的目标')
                assert unload_blocked(), 'changed intent must warn before leaving'
                expect(page.locator('#transcript')).to_have_attribute('readonly', '')
                accept_dialog[0] = False
                with page.expect_event('dialog') as reload_dialog:
                    page.evaluate('window.location.reload()')
                assert reload_dialog.value.type == 'beforeunload'
                expect(page.locator('#intent-topic')).to_have_value('尚未提交的目标')
                close = page.get_by_role('button', name='收起', exact=True)
                close.click()
                expect(close).to_be_focused()
                expect(page.locator('#intent-topic')).to_have_value('尚未提交的目标')
                accept_dialog[0] = True
                close.click()
                expect(page.locator('#transcript')).not_to_have_attribute('readonly', '')
                page.get_by_role('button', name='更改项目目标').click()
                expect(page.locator('#intent-topic')).to_have_value(original_topic)
                page.locator('#intent-topic').fill('新的恢复目标')
                intent_pattern = f'**/api/local/projects/{project_id}/intent'
                captured, handler = lose_after_commit(intent_pattern, 200)
                page.get_by_role('button', name='确认更新目标').click()
                page.get_by_text('更新结果未知', exact=False).wait_for(timeout=15000)
                page.unroute(intent_pattern, handler)
                assert captured[0]['intentId'] != intent
                reload_page()
                check_and_dismiss('更新目标', '该请求已提交')

                # A committed but delayed response must not overwrite a later edit.
                page.get_by_role('button', name='更改项目目标').click()
                page.locator('#intent-topic').fill('延迟响应目标')
                page.evaluate('''() => {
                  const original = window.fetch;
                  window.fetch = async (input, init) => {
                    const response = await original(input, init);
                    if (String(input).endsWith('/intent') && init?.method === 'POST') {
                      await new Promise(resolve => { window.__releaseIntentResponse = resolve; });
                    }
                    return response;
                  };
                }''')
                page.get_by_role('button', name='确认更新目标').click()
                page.wait_for_function('typeof window.__releaseIntentResponse === "function"')
                expect(page.locator('#intent-topic')).to_be_disabled()
                expect(page.locator('#intent-keyword')).to_be_disabled()
                expect(page.locator('#intent-duration')).to_be_disabled()
                page.evaluate('window.__releaseIntentResponse()')
                page.get_by_text('已读取当前项目目标', exact=False).wait_for(timeout=15000)
                expect(page.locator('#topic')).to_have_value('延迟响应目标')

                # No server commit: unknown remains unknown and is not replayed.
                page.get_by_text('当前目标尚无保存版本', exact=False).wait_for(timeout=15000)
                page.route(save_pattern, lambda route: route.abort('failed'))
                page.get_by_role('button', name='保存片段', exact=True).click()
                page.get_by_text('保存结果未知', exact=False).wait_for(timeout=15000)
                page.unroute(save_pattern)
                reload_page()
                page.get_by_text('当前目标尚无保存版本', exact=False).wait_for(timeout=15000)
                page.get_by_role('button', name='保存片段', exact=True).click()
                page.get_by_text('该项目仍有未确认的操作', exact=False).wait_for(timeout=15000)
                row = item('保存片段')
                row.get_by_role('button', name='核对结果').click()
                row.get_by_text('暂未查到已提交记录', exact=False).wait_for(timeout=15000)
                assert len(records()) == 1
                assert projects.get_project(project_id, owner_a)['revision'] == 3
                # Expiry/revocation followed by signing back into the same
                # account must not discard its unresolved local clue.
                csrf = page.evaluate("() => decodeURIComponent(document.cookie.match(/(?:^|; )cutflow_csrf=([^;]+)/)[1])")
                revoked = context.request.delete(base + '/api/local/session', headers={'X-Cutflow-CSRF': csrf})
                assert revoked.status == 204
                row.get_by_role('button', name='核对结果').click()
                page.locator('#invitation').wait_for(timeout=15000)
                login(page, owner_a)
                assert len(records()) == 1
                row = item('保存片段')
                row.get_by_role('button', name='核对结果').click()
                row.get_by_text('暂未查到已提交记录', exact=False).wait_for(timeout=15000)
                page.get_by_role('button', name='退出登录').click()
                page.locator('#invitation').wait_for(timeout=15000)
                assert not records()
                login(page, owner_b)
                assert panel().count() == 0
                assert not errors, errors
                context.close()

                # Storage denial must not block an otherwise valid operation.
                denied = browser.new_context(viewport={'width': 390, 'height': 844})
                denied.add_init_script("Object.defineProperty(window, 'sessionStorage', {get() { throw new DOMException('blocked') }})")
                tab = denied.new_page()
                tab.on('dialog', lambda dialog: dialog.accept())
                tab.goto(base + '/', wait_until='domcontentloaded')
                login(tab, owner_a)
                tab.get_by_text('无法读取本标签页的请求恢复线索', exact=False).wait_for(timeout=15000)
                tab.locator('#topic').fill('存储拒绝测试')
                tab.locator('#transcript').fill('0-45 存储拒绝测试的原文。')
                tab.get_by_role('button', name='查找候选片段').click()
                tab.get_by_role('button', name='从原文手选').click()
                tab.get_by_role('button', name='创建本地项目').click()
                tab.get_by_text('本地项目已创建', exact=False).wait_for(timeout=15000)
                denied.close()

                # A temporary read failure must not overwrite earlier clues
                # even if writes would otherwise succeed.
                preserved = browser.new_context(viewport={'width': 390, 'height': 844})
                tab = preserved.new_page()
                tab.on('dialog', lambda dialog: dialog.accept())
                tab.goto(base + '/', wait_until='domcontentloaded')
                login(tab, owner_a)
                storage_key = 'cutflow.pending-project-requests.v1:' + owner_a
                old_record = json.dumps([{'kind': 'create', 'key': 'earlier-request'}])
                tab.evaluate('([key, value]) => sessionStorage.setItem(key, value)', [storage_key, old_record])
                tab.add_init_script('''(() => { const original = Storage.prototype.getItem;
                    window.__nativeStorageGet = original;
                    Storage.prototype.getItem = function(key) {
                        if (key.startsWith('cutflow.pending-project-requests.v1:')) throw new DOMException('blocked');
                        return original.call(this, key);
                    }; })();''')
                tab.reload(wait_until='domcontentloaded')
                tab.get_by_text('无法读取本标签页的请求恢复线索', exact=False).wait_for(timeout=15000)
                tab.locator('#topic').fill('读取失败保护测试')
                tab.locator('#transcript').fill('0-45 读取失败保护测试的原文。')
                tab.get_by_role('button', name='查找候选片段').click()
                tab.get_by_role('button', name='从原文手选').click()
                tab.get_by_role('button', name='创建本地项目').click()
                tab.get_by_text('本地项目已创建', exact=False).wait_for(timeout=15000)
                assert tab.evaluate('(key) => window.__nativeStorageGet.call(sessionStorage, key)', storage_key) == old_record
                preserved.close()
                browser.close()
        finally:
            for process in (vite, api):
                stop_test_process(process)
            for stream in logs:
                stream.close()
    print(json.dumps({'ok': True, 'checks': ['keyboard_selection_and_status', 'create', 'save', 'restore', 'intent_edit_safety', 'intent', 'unknown_not_replayed',
                                              'same_account_relogin', 'logout_isolation', 'storage_denied',
                                              'unreadable_record_not_overwritten']}, ensure_ascii=False))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
