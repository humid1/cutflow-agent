"""Exercise guarded H5 restoration using simulated back-forward-cache events."""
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
        raise SystemExit('API port 8000 is already in use.')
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
        sentences = [{'id': 's1', 'startMs': 0, 'endMs': 45000, 'text': '账号甲原文'}]
        project = projects.create(sentences, [dict(s) for s in sentences], 45000, '', topic='账号甲主题', owner_id=owner_a)
        projects.save(project['id'], project['intentId'], 0, 's1', 's1', [], 'contain', owner_id=owner_a)
        instance = bind(components(projects.database, jobs.database, uploads.root, artifacts, auth.database))
        env = {key: value for key, value in os.environ.items() if not key.startswith('CUTFLOW_') and key != 'PYTHONPATH'}
        env.update({'CUTFLOW_LOCAL_DB': str(projects.database), 'CUTFLOW_JOBS_DB': str(jobs.database),
                    'CUTFLOW_UPLOAD_DIR': str(uploads.root), 'CUTFLOW_ARTIFACT_DIR': str(artifacts),
                    'CUTFLOW_AUTH_DB': str(auth.database), 'CUTFLOW_INSTANCE_ID': instance})
        port = free_port()
        while port < 49152:
            port = free_port()
        base = f'http://127.0.0.1:{port}'
        logs = [(root / name).open('w', encoding='utf-8') for name in ('api.log', 'vite.log')]
        api = subprocess.Popen([str(python), '-m', 'uvicorn', 'apps.api.main:app', '--host', '127.0.0.1',
                                '--port', '8000', '--log-level', 'warning'], cwd=ROOT, env=env,
                               stdout=logs[0], stderr=subprocess.STDOUT)
        vite = subprocess.Popen([shutil.which('node') or 'node', str(ROOT / 'apps/h5/node_modules/vite/bin/vite.js'),
                                 '--host', '127.0.0.1', '--port', str(port), '--strictPort'],
                                cwd=ROOT / 'apps/h5', env=env, stdout=logs[1], stderr=subprocess.STDOUT)
        try:
            wait_http('http://127.0.0.1:8000/health', api)
            wait_http(base + '/', vite)
            with sync_playwright() as playwright:
                browser = playwright.chromium.launch(headless=True)
                context = browser.new_context(viewport={'width': 390, 'height': 844})
                context.add_init_script("Object.defineProperty(window, 'BroadcastChannel', {value: undefined})")
                page = context.new_page()
                errors = []
                page.on('pageerror', lambda error: errors.append(str(error)))
                page.on('dialog', lambda dialog: dialog.accept())
                page.goto(base + '/?project=' + project['id'], wait_until='domcontentloaded')
                page.locator('#invitation').fill(auth.issue_invitation(owner_a))
                page.get_by_role('button', name='登录', exact=True).click()
                page.locator('#topic').wait_for(timeout=15000)
                probe = context.new_page()
                probe.on('dialog', lambda dialog: dialog.accept())
                probe.goto(base + '/?project=' + project['id'], wait_until='domcontentloaded')
                probe.get_by_text('已恢复第 1 版', exact=False).wait_for(timeout=15000)
                probe.locator('#caption-s1').fill('后退缓存真实浏览器探测')
                probe.evaluate("window.__cachedReturn = false; window.addEventListener('pageshow', e => { if (e.persisted) window.__cachedReturn = true; })")
                probe.goto('about:blank', wait_until='domcontentloaded')
                probe.go_back(wait_until='domcontentloaded')
                actual_cache = probe.evaluate('window.__cachedReturn === true')
                if actual_cache:
                    expect(probe.locator('.shell')).to_be_visible(timeout=15000)
                    expect(probe.locator('#caption-s1')).to_have_value('后退缓存真实浏览器探测')
                probe.close()
                # Login clears old deep links; open the project explicitly afterward.
                page.goto(base + '/?project=' + project['id'], wait_until='domcontentloaded')
                page.get_by_text('已恢复第 1 版', exact=False).wait_for(timeout=15000)
                page.locator('#caption-s1').fill('尚未保存的字幕')
                page.get_by_role('button', name='更改项目目标').click()
                page.locator('#intent-topic').fill('尚未提交的目标')

                def hide():
                    page.evaluate("window.dispatchEvent(new PageTransitionEvent('pagehide', {persisted: true}))")
                    expect(page.locator('.shell')).to_be_hidden()
                    expect(page.locator('#resume-guard')).to_be_visible()

                def show():
                    page.evaluate("window.dispatchEvent(new PageTransitionEvent('pageshow', {persisted: true}))")

                hide()
                page.route('**/api/local/session', lambda route: route.abort('failed'))
                show()
                page.get_by_text('无法确认页面状态', exact=False).wait_for(timeout=15000)
                expect(page.locator('.shell')).to_be_hidden()
                expect(page.locator('#resume-retry')).to_be_focused()
                page.unroute('**/api/local/session')
                page.get_by_role('button', name='重试核验').click()
                expect(page.locator('.shell')).to_be_visible(timeout=15000)
                expect(page.locator('#caption-s1')).to_be_focused()
                expect(page.locator('#caption-s1')).to_have_value('尚未保存的字幕')
                expect(page.locator('#intent-topic')).to_have_value('尚未提交的目标')

                # Unconfirmed request clues from before caching must survive an
                # offline resume check and be usable once verification passes.
                page.evaluate('''([key, value]) => sessionStorage.setItem(key, value)''',
                              ['cutflow.pending-project-requests.v1:' + owner_a,
                               json.dumps([{'kind': 'save', 'key': 'cached-request', 'projectId': project['id']}])])
                page.reload(wait_until='domcontentloaded')
                page.get_by_text('项目操作结果核对', exact=True).wait_for(timeout=15000)
                # Reload drops unsaved memory by design; re-open and re-enter content.
                page.goto(base + '/?project=' + project['id'], wait_until='domcontentloaded')
                page.get_by_text('已恢复第 1 版', exact=False).wait_for(timeout=15000)
                page.locator('#caption-s1').fill('缓存前的未保存字幕')
                page.get_by_role('button', name='更改项目目标').click()
                page.locator('#intent-topic').fill('缓存前的未提交目标')
                hide()
                page.route('**/api/local/session', lambda route: route.abort('failed'))
                show()
                page.get_by_text('无法确认页面状态', exact=False).wait_for(timeout=15000)
                page.unroute('**/api/local/session')
                page.get_by_role('button', name='重试核验').click()
                expect(page.locator('.shell')).to_be_visible(timeout=15000)
                expect(page.locator('#caption-s1')).to_have_value('缓存前的未保存字幕')
                expect(page.locator('#intent-topic')).to_have_value('缓存前的未提交目标')
                assert len(json.loads(page.evaluate(
                    '(key) => sessionStorage.getItem(key)',
                    'cutflow.pending-project-requests.v1:' + owner_a))) == 1
                page.evaluate("sessionStorage.removeItem('cutflow.pending-project-requests.v1:' + %s)" % json.dumps(owner_a))

                hide()
                page.route('**/availability', lambda route: route.abort('failed'))
                show()
                page.get_by_text('无法确认页面状态', exact=False).wait_for(timeout=15000)
                expect(page.locator('.shell')).to_be_hidden()
                page.unroute('**/availability')
                page.get_by_role('button', name='重试核验').click()
                expect(page.locator('.shell')).to_be_visible(timeout=15000)
                expect(page.locator('#caption-s1')).to_have_value('缓存前的未保存字幕')

                # A result from an earlier resume must not uncover a later hide.
                page.evaluate('''() => {
                  const original = window.fetch;
                  let delayed = false;
                  window.fetch = async (input, init) => {
                    const response = await original(input, init);
                    if (!delayed && String(input).endsWith('/availability')) {
                      delayed = true;
                      await new Promise(resolve => { window.__releaseAvailability = resolve; });
                    }
                    return response;
                  };
                }''')
                hide()
                show()
                page.wait_for_function('typeof window.__releaseAvailability === "function"')
                hide()
                page.evaluate('window.__releaseAvailability()')
                page.wait_for_timeout(200)
                expect(page.locator('.shell')).to_be_hidden()
                show()
                expect(page.locator('.shell')).to_be_visible(timeout=15000)
                expect(page.locator('#caption-s1')).to_have_value('缓存前的未保存字幕')

                hide()
                projects.begin_deletion(project['id'], owner_id=owner_a)
                show()
                page.get_by_text('当前项目已到期或不可访问', exact=False).wait_for(timeout=15000)
                expect(page.locator('#transcript')).to_have_value('')
                assert page.locator('#caption-s1').count() == 0

                # An out-of-band cookie switch must never uncover A's cached data.
                page.locator('#topic').fill('账号甲私密草稿')
                hide()
                switched = context.request.post(base + '/api/local/session', headers={'X-Cutflow-Login': '1'},
                                                data={'invitation': auth.issue_invitation(owner_b)})
                assert switched.status == 200
                show()
                page.wait_for_function("() => document.querySelector('#topic')?.value === ''", timeout=15000)
                assert context.request.get(base + '/api/local/session').json()['accountId'] == owner_b
                assert not errors, errors
                context.close()
                browser.close()
        finally:
            for process in (vite, api):
                stop_test_process(process)
            for stream in logs:
                stream.close()
    print(json.dumps({'ok': True, 'checks': ['same_account', 'session_offline_retry', 'project_offline_retry', 'stale_response',
                                              'project_deleted', 'account_switch', 'focus_and_clue_preservation'], 'actualCacheHit': actual_cache}, ensure_ascii=False))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
