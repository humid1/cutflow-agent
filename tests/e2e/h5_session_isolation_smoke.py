"""Exercise stale H5 workspace requests after an out-of-band session switch."""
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
from h5_deep_link_smoke import free_port, port_free, wait_http


def main() -> int:
    from playwright.sync_api import sync_playwright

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
        account_a, account_b = auth.create_account(), auth.create_account()
        invite_a, invite_b = auth.issue_invitation(account_a), auth.issue_invitation(account_b)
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
                context.add_init_script("Object.defineProperty(window, 'BroadcastChannel', {value: undefined});")
                page = context.new_page()
                errors = []
                page.on('pageerror', lambda error: errors.append(str(error)))
                page.goto(base + '/', wait_until='domcontentloaded')
                page.locator('#invitation').fill(invite_a)
                page.get_by_role('button', name='登录', exact=True).click()
                page.locator('#topic').wait_for(timeout=15000)
                page.locator('#topic').fill('旧账号待保存的窗边布光')
                page.locator('#transcript').fill('0-45 窗边布光需要保留的原文。')
                page.get_by_role('button', name='查找候选片段').click()
                page.get_by_role('button', name='从原文手选').click()
                create = page.get_by_role('button', name='创建本地项目')
                create.wait_for(timeout=15000)
                pending_keys = []
                def drop_first(route):
                    if route.request.method == 'POST':
                        pending_keys.append(route.request.headers['idempotency-key'])
                        route.abort('failed')
                    else:
                        route.continue_()
                pattern = '**/api/local/projects'
                page.route(pattern, drop_first)
                create.click()
                page.get_by_text('创建结果未知，请直接重试当前内容。', exact=False).wait_for(timeout=15000)
                page.unroute(pattern, drop_first)
                # APIRequestContext shares cookies with the page but sends no storage
                # event or BroadcastChannel message to its stale workspace.
                switched = context.request.post(base + '/api/local/session', headers={'X-Cutflow-Login': '1'},
                                                data={'invitation': invite_b})
                assert switched.status == 200, switched.status
                assert page.locator('#topic').input_value() == '旧账号待保存的窗边布光'
                with page.expect_response(lambda response: response.url.endswith('/api/local/projects') and
                                          response.request.method == 'POST', timeout=15000) as response_info:
                    create.click()
                response = response_info.value
                assert response.status == 409, response.status
                assert response.headers.get('x-cutflow-session-changed') == '1'
                assert response.request.headers.get('x-cutflow-expected-account') == account_a
                assert response.request.headers.get('x-cutflow-csrf') == switched.json()['csrfToken']
                assert response.request.headers.get('idempotency-key') == pending_keys[0]
                page.wait_for_function("() => document.querySelector('#topic')?.value === ''", timeout=15000)
                session = context.request.get(base + '/api/local/session').json()
                assert session['accountId'] == account_b
                assert projects.list_projects(owner_id=account_a)['projects'] == []
                assert projects.list_projects(owner_id=account_b)['projects'] == []
                assert not errors, errors
                context.close()
                browser.close()
        finally:
            for process in (vite, api):
                process.terminate()
                try:
                    process.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait(timeout=5)
            for stream in logs:
                stream.close()
        print(json.dumps({'ok': True, 'checks': ['out_of_band_switch', 'lost_request_retry_fenced',
                                                  'no_cross_account_project']}, ensure_ascii=False))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
