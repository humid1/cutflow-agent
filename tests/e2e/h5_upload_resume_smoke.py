"""Exercise browser upload recovery with account changes and storage failures."""
from __future__ import annotations

import hashlib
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
from workers.media.probe import probe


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
        instance = bind(components(projects.database, jobs.database, uploads.root, artifacts, auth.database))
        linked_sentences = [{'id': 's1', 'startMs': 0, 'endMs': 45000, 'text': '测试原文'}]
        linked_project = projects.create(linked_sentences, linked_sentences, 45000, '',
                                         topic='存储不可用也能读取', owner_id=account_b)
        variants = []
        for index in range(4):
            directory = root / str(index)
            directory.mkdir()
            variants.append(directory / 'same-name.mp4')
        subprocess.run(['ffmpeg', '-v', 'error', '-y', '-f', 'lavfi', '-i', 'color=red:s=160x90:r=10:d=61',
                        '-f', 'lavfi', '-i', 'sine=frequency=440:duration=61', '-c:v', 'libx264',
                        '-preset', 'ultrafast', '-pix_fmt', 'yuv420p', '-c:a', 'aac',
                        '-metadata', 'comment=CutFlow-Variant-AAAA', '-shortest', str(variants[0])],
                       check=True, capture_output=True, timeout=120)
        original = variants[0].read_bytes()
        marker = b'CutFlow-Variant-AAAA'
        assert original.count(marker) == 1
        for index, suffix in enumerate((b'BBBB', b'CCCC', b'DDDD'), start=1):
            variants[index].write_bytes(original.replace(marker, b'CutFlow-Variant-' + suffix))
            assert variants[index].stat().st_size == len(original)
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
                page.on('dialog', lambda dialog: dialog.accept())
                page.goto(base + '/', wait_until='domcontentloaded')
                def login(account):
                    page.locator('#invitation').fill(auth.issue_invitation(account))
                    page.get_by_role('button', name='登录', exact=True).click()
                    page.locator('#topic').wait_for(timeout=15000)
                def logout():
                    page.get_by_role('button', name='退出登录').click()
                    page.locator('#invitation').wait_for(timeout=15000)
                def choose(file):
                    page.locator('#video-file').set_input_files(str(file))
                    page.locator('label.consent input[type="checkbox"]').first.check()
                def submit():
                    page.get_by_role('button', name='上传素材到本地服务', exact=True).click()
                def interrupted(file):
                    choose(file)
                    seen = []
                    def lose_response(route):
                        if route.request.method != 'PATCH':
                            route.continue_()
                            return
                        upstream = route.fetch()
                        assert upstream.status == 200, upstream.status
                        seen.append(route.request.url)
                        route.fulfill(status=503, content_type='application/json', body='{"detail":"lost"}')
                    page.route('**/api/local/uploads/*', lose_response)
                    submit()
                    page.get_by_text('上传中断，请重试以恢复进度。', exact=False).wait_for(timeout=30000)
                    page.unroute('**/api/local/uploads/*', lose_response)
                    assert len(seen) == 1
                def complete(file):
                    choose(file)
                    with page.expect_response(lambda response: response.url.endswith('/finish') and
                                              response.request.method == 'POST', timeout=30000) as finish_info:
                        submit()
                    assert finish_info.value.status == 200, finish_info.value.status
                    page.get_by_text('素材已上传并通过格式检查。', exact=False).wait_for(timeout=30000)
                def scoped(account, file):
                    content = file.read_bytes()
                    digest = hashlib.sha256(content).hexdigest()
                    return f'cutflow-upload:v2:{account}:{digest}:{len(content)}'
                def record(key):
                    raw = page.evaluate('(key) => localStorage.getItem(key)', key)
                    return json.loads(raw) if raw else None

                login(account_a)
                interrupted(variants[0])
                a_record = record(scoped(account_a, variants[0]))
                assert a_record and uploads.status(a_record['id'], account_a)['offset'] == len(original)
                # Old API status responses without a digest cannot safely prove
                # that a stored id refers to the selected file.
                def old_status(route):
                    if route.request.method != 'GET':
                        route.continue_()
                        return
                    upstream = route.fetch()
                    body = upstream.json()
                    body.pop('sha256', None)
                    headers = {key: value for key, value in upstream.headers.items()
                               if key.lower() not in ('content-length', 'content-encoding')}
                    route.fulfill(status=upstream.status, headers=headers, body=json.dumps(body))
                page.route('**/api/local/uploads/*', old_status)
                submit()
                page.get_by_text('上传服务版本过旧或状态异常，请更新本地服务后重试。', exact=False).wait_for(timeout=30000)
                page.unroute('**/api/local/uploads/*', old_status)
                assert uploads.status(a_record['id'], account_a)['state'] == 'OPEN'
                logout()
                login(account_b)
                interrupted(variants[0])
                b_record = record(scoped(account_b, variants[0]))
                assert b_record and a_record['id'] != b_record['id']
                assert record(scoped(account_a, variants[0]))['id'] == a_record['id']
                logout()
                login(account_a)
                complete(variants[0])
                assert uploads.status(a_record['id'], account_a)['state'] == 'COMPLETE'
                assert record(scoped(account_b, variants[0]))['id'] == b_record['id']
                logout()
                login(account_b)
                complete(variants[0])
                assert uploads.status(b_record['id'], account_b)['state'] == 'COMPLETE'
                # Another tab updates the scoped record after this page has
                # removed its previous session. The page must read the new one.
                other_key = 'other-tab-request'
                other_id = uploads.create(len(original), hashlib.sha256(original).hexdigest(), other_key, account_b)
                uploads.append(other_id, 0, original[:1024], account_b)
                other_tab = context.new_page()
                other_tab.goto(base + '/', wait_until='domcontentloaded')
                other_tab.evaluate('([key, value]) => localStorage.setItem(key, value)',
                                   [scoped(account_b, variants[0]), json.dumps({'key': other_key, 'id': other_id})])
                page.bring_to_front()
                complete(variants[0])
                assert uploads.status(other_id, account_b)['state'] == 'COMPLETE'
                other_tab.close()
                # A second tab may complete and remove the shared browser
                # pointer while this tab still has an unknown PATCH result.
                interrupted(variants[0])
                pending = record(scoped(account_b, variants[0]))
                pending_id = pending['id']
                other_tab = context.new_page()
                other_tab.on('dialog', lambda dialog: dialog.accept())
                other_tab.goto(base + '/', wait_until='domcontentloaded')
                other_tab.locator('#topic').wait_for(timeout=15000)
                other_tab.locator('#video-file').set_input_files(str(variants[0]))
                other_tab.locator('label.consent input[type="checkbox"]').first.check()
                with other_tab.expect_response(lambda response: response.url.endswith('/finish') and
                                               response.request.method == 'POST', timeout=30000) as finish_info:
                    other_tab.get_by_role('button', name='上传素材到本地服务', exact=True).click()
                assert finish_info.value.status == 200
                assert uploads.status(pending_id, account_b)['state'] == 'COMPLETE'
                page.bring_to_front()
                with page.expect_response(lambda response: response.url.endswith('/' + pending_id) and
                                          response.request.method == 'GET', timeout=30000) as status_info:
                    submit()
                assert status_info.value.status == 200
                page.get_by_text('素材已上传并通过格式检查。', exact=False).wait_for(timeout=30000)
                other_tab.close()
                # A stale/corrupt browser record points to a different file of
                # exactly the same size. The server digest must prevent reuse.
                page.evaluate('([key, value]) => localStorage.setItem(key, value)',
                              [scoped(account_b, variants[1]), json.dumps({'key': 'stale-record', 'id': b_record['id']})])
                interrupted(variants[1])
                different = record(scoped(account_b, variants[1]))
                assert different and different['id'] != b_record['id']
                assert variants[0].name == variants[1].name and variants[0].stat().st_size == variants[1].stat().st_size
                submit()
                page.get_by_text('素材已上传并通过格式检查。', exact=False).wait_for(timeout=30000)
                assert uploads.status(different['id'], account_b)['state'] == 'COMPLETE'

                # A legacy entry with an id can only be adopted by its owner.
                logout()
                login(account_a)
                legacy_data = variants[2].read_bytes()
                legacy_digest = hashlib.sha256(legacy_data).hexdigest()
                legacy_key = 'legacy-request-test'
                legacy_id = uploads.create(len(legacy_data), legacy_digest, legacy_key, account_a)
                uploads.append(legacy_id, 0, legacy_data[:1024], account_a)
                old_storage_key = f'cutflow-upload:{legacy_digest}:{len(legacy_data)}'
                old_record = json.dumps({'key': legacy_key, 'id': legacy_id})
                page.evaluate('([key, value]) => localStorage.setItem(key, value)', [old_storage_key, old_record])
                complete(variants[2])
                assert uploads.status(legacy_id, account_a)['state'] == 'COMPLETE'
                assert page.evaluate('(key) => localStorage.getItem(key)', old_storage_key) == old_record
                assert record(scoped(account_a, variants[2])) == {'legacySnapshot': old_record}
                newer_key = 'legacy-request-next'
                newer_id = uploads.create(len(legacy_data), legacy_digest, newer_key, account_a)
                uploads.append(newer_id, 0, legacy_data[:1024], account_a)
                newer_record = json.dumps({'key': newer_key, 'id': newer_id})
                page.evaluate('([key, value]) => localStorage.setItem(key, value)', [old_storage_key, newer_record])
                complete(variants[2])
                assert uploads.status(newer_id, account_a)['state'] == 'COMPLETE'
                assert record(scoped(account_a, variants[2])) == {'legacySnapshot': newer_record}
                logout()
                login(account_b)
                complete(variants[2])
                with uploads.connect() as db:
                    rows = db.execute('SELECT id, owner_id FROM uploads WHERE digest=? ORDER BY owner_id',
                                      (legacy_digest,)).fetchall()
                assert len(rows) == 3 and {row['owner_id'] for row in rows} == {account_a, account_b}
                assert page.evaluate('(key) => localStorage.getItem(key)', old_storage_key) == newer_record

                # A legacy request key without an id can be resolved through the
                # server's per-owner idempotency scope after a lost create response.
                logout()
                login(account_a)
                key_data = variants[3].read_bytes()
                key_digest = hashlib.sha256(key_data).hexdigest()
                old_key = 'legacy-key-only'
                key_id = uploads.create(len(key_data), key_digest, old_key, account_a)
                uploads.append(key_id, 0, key_data[:1024], account_a)
                page.evaluate('([key, value]) => localStorage.setItem(key, value)',
                              [f'cutflow-upload:{key_digest}:{len(key_data)}', json.dumps({'key': old_key})])
                complete(variants[3])
                assert uploads.status(key_id, account_a)['state'] == 'COMPLETE'
                # A legacy request key that belongs to another same-sized file
                # must not trap the user in a permanent idempotency conflict.
                wrong_key_record = json.dumps({'key': legacy_key})
                page.evaluate('([key, value]) => localStorage.setItem(key, value)',
                              [f'cutflow-upload:{key_digest}:{len(key_data)}', wrong_key_record])
                choose(variants[3])
                submit()
                page.get_by_text('续传记录已失效或与所选文件不匹配，请重试新建上传。', exact=False).wait_for(timeout=30000)
                with page.expect_response(lambda response: response.url.endswith('/finish') and
                                          response.request.method == 'POST', timeout=30000) as finish_info:
                    submit()
                assert finish_info.value.status == 200
                assert uploads.status(legacy_id, account_a)['state'] == 'COMPLETE'

                # A corrupt committed prefix must stay available for operator
                # review, both during append and at final whole-file validation.
                assert 70000 < len(original) < 8 * 1024 * 1024
                bad_key = 'corrupt-prefix-test'
                bad_id = uploads.create(len(original), hashlib.sha256(original).hexdigest(), bad_key, account_a)
                offset = len(original) - 2048
                uploads.append(bad_id, 0, original[:offset - 1024], account_a)
                uploads.append(bad_id, offset - 1024, original[offset - 1024:offset], account_a)
                bad_path = uploads._path(bad_id)
                corrupt = bytearray(original[:offset])
                corrupt[-1] ^= 1
                bad_path.write_bytes(corrupt)
                page.evaluate('([key, value]) => localStorage.setItem(key, value)',
                              [scoped(account_a, variants[0]), json.dumps({'key': bad_key, 'id': bad_id})])
                choose(variants[0])
                with page.expect_response(lambda response: response.url.endswith('/' + bad_id) and
                                          response.request.method == 'PATCH', timeout=30000) as blocked:
                    submit()
                assert blocked.value.status == 409 and blocked.value.json()['detail']['code'] == 'PREFIX_CORRUPT'
                page.get_by_text('上传前缀或校验记录异常，请停止续传并联系本机管理员核查。', exact=False).wait_for(timeout=30000)
                assert bad_path.read_bytes() == corrupt and record(scoped(account_a, variants[0]))['id'] == bad_id
                corrupt = bytearray(original[:offset])
                corrupt[0] ^= 1
                bad_path.write_bytes(corrupt)
                with page.expect_response(lambda response: response.url.endswith('/' + bad_id + '/finish') and
                                          response.request.method == 'POST', timeout=30000) as failed_finish:
                    submit()
                assert failed_finish.value.status == 422 and failed_finish.value.json()['detail']['code'] == 'DIGEST_MISMATCH'
                page.get_by_text('上传内容校验不一致，请停止续传并联系本机管理员核查。', exact=False).wait_for(timeout=30000)
                assert bad_path.exists() and uploads.status(bad_id, account_a)['state'] == 'OPEN'
                assert record(scoped(account_a, variants[0]))['id'] == bad_id
                bad_path.write_bytes(original)
                submit()
                page.get_by_text('素材已上传并通过格式检查。', exact=False).wait_for(timeout=30000)
                assert uploads.status(bad_id, account_a)['state'] == 'COMPLETE'

                missing_data = variants[1].read_bytes()
                missing_key = 'missing-prefix-test'
                missing_id = uploads.create(len(missing_data), hashlib.sha256(missing_data).hexdigest(), missing_key, account_a)
                uploads.append(missing_id, 0, missing_data[:1024], account_a)
                missing_path = uploads._path(missing_id)
                missing_path.unlink()
                page.evaluate('([key, value]) => localStorage.setItem(key, value)',
                              [scoped(account_a, variants[1]), json.dumps({'key': missing_key, 'id': missing_id})])
                choose(variants[1])
                with page.expect_response(lambda response: response.url.endswith('/' + missing_id) and
                                          response.request.method == 'PATCH', timeout=30000) as missing_response:
                    submit()
                assert missing_response.value.status == 409 and missing_response.value.json()['detail']['code'] == 'DATA_MISSING'
                page.get_by_text('上传文件缺失或截短，请停止续传并联系本机管理员核查。', exact=False).wait_for(timeout=30000)
                assert not missing_path.exists() and record(scoped(account_a, variants[1]))['id'] == missing_id
                missing_path.write_bytes(missing_data[:1024])
                submit()
                page.get_by_text('素材已上传并通过格式检查。', exact=False).wait_for(timeout=30000)
                assert uploads.status(missing_id, account_a)['state'] == 'COMPLETE'
                assert not errors, errors
                context.close()

                # With storage entirely denied or only writes quota-blocked, the
                # same page retains the session after a malformed PATCH response.
                for blocked in ('all', 'write', 'read', 'read-late'):
                    isolated = browser.new_context(viewport={'width': 390, 'height': 844})
                    methods = (['getItem', 'setItem', 'removeItem'] if blocked == 'all'
                               else ['setItem'] if blocked == 'write' else ['getItem'] if blocked == 'read' else [])
                    isolated.add_init_script('''(methods => methods.forEach(name =>
                        Object.defineProperty(Storage.prototype, name, {value() { throw new DOMException('blocked', 'QuotaExceededError') }})))(%s)''' % json.dumps(methods))
                    tab = isolated.new_page()
                    tab.on('dialog', lambda dialog: dialog.accept())
                    tab.goto(base + '/', wait_until='domcontentloaded')
                    tab.locator('#invitation').fill(auth.issue_invitation(account_b))
                    tab.get_by_role('button', name='登录', exact=True).click()
                    tab.locator('#topic').wait_for(timeout=15000)
                    if blocked == 'all':
                        tab.goto(base + '/?project=' + linked_project['id'], wait_until='domcontentloaded')
                        tab.wait_for_function("() => document.querySelector('#topic')?.value === '存储不可用也能读取'", timeout=15000)
                    tab.locator('#video-file').set_input_files(str(variants[1]))
                    tab.locator('label.consent input[type="checkbox"]').first.check()
                    created_ids = []
                    def malformed_create(route):
                        if route.request.method != 'POST':
                            route.continue_()
                            return
                        upstream = route.fetch()
                        assert upstream.status == 201
                        created_ids.append(upstream.json()['id'])
                        headers = {key: value for key, value in upstream.headers.items()
                                   if key.lower() not in ('content-length', 'content-encoding')}
                        route.fulfill(status=201, headers=headers, body='{"id":"bad","offset":0}')
                    tab.route('**/api/local/uploads', malformed_create)
                    tab.get_by_role('button', name='上传素材到本地服务', exact=True).click()
                    tab.get_by_text('上传会话响应异常，请重试恢复进度。', exact=False).wait_for(timeout=30000)
                    tab.unroute('**/api/local/uploads', malformed_create)
                    if blocked == 'read-late':
                        tab.evaluate("Object.defineProperty(Storage.prototype, 'getItem', {value() { throw new DOMException('blocked') }})")
                    seen = []
                    def malformed(route):
                        if route.request.method != 'PATCH':
                            route.continue_()
                            return
                        upstream = route.fetch()
                        assert upstream.status == 200
                        headers = {key: value for key, value in upstream.headers.items()
                                   if key.lower() not in ('content-length', 'content-encoding')}
                        seen.append(route.request.url.rsplit('/', 1)[-1])
                        route.fulfill(status=200, headers=headers, body='{"offset":0}')
                    tab.route('**/api/local/uploads/*', malformed)
                    tab.get_by_role('button', name='上传素材到本地服务', exact=True).click()
                    tab.get_by_text('上传进度响应异常，请重试。', exact=False).wait_for(timeout=30000)
                    tab.get_by_text('浏览器无法保存上传进度', exact=False).wait_for(timeout=15000)
                    tab.unroute('**/api/local/uploads/*', malformed)
                    tab.get_by_role('button', name='上传素材到本地服务', exact=True).click()
                    tab.get_by_text('素材已上传并通过格式检查。', exact=False).wait_for(timeout=30000)
                    tab.get_by_text('浏览器无法保存上传进度', exact=False).wait_for(timeout=15000)
                    assert len(seen) == 1 and seen[0] == created_ids[0]
                    assert uploads.status(seen[0], account_b)['state'] == 'COMPLETE'
                    isolated.close()

                # Two same-account tabs cannot coordinate via browser storage.
                # They use different keys but the API joins the open session.
                coordinated = browser.new_context(viewport={'width': 390, 'height': 844})
                coordinated.add_init_script('''for (const name of ['getItem', 'setItem', 'removeItem'])
                    Object.defineProperty(Storage.prototype, name, {value() { throw new DOMException('blocked') }});''')
                first = coordinated.new_page()
                first.goto(base + '/', wait_until='domcontentloaded')
                first.locator('#invitation').fill(auth.issue_invitation(account_b))
                first.get_by_role('button', name='登录', exact=True).click()
                first.locator('#topic').wait_for(timeout=15000)
                second = coordinated.new_page()
                second.goto(base + '/', wait_until='domcontentloaded')
                second.locator('#topic').wait_for(timeout=15000)
                def prepare_shared(tab):
                    tab.bring_to_front()
                    tab.locator('#video-file').set_input_files(str(variants[3]))
                    tab.locator('label.consent input[type="checkbox"]').first.check()
                    def stop_patch(route):
                        if route.request.method == 'PATCH':
                            route.fulfill(status=503, content_type='application/json', body='{"detail":"paused"}')
                        else:
                            route.continue_()
                    tab.route('**/api/local/uploads/*', stop_patch)
                    with tab.expect_response(lambda response: response.url.endswith('/api/local/uploads') and
                                             response.request.method == 'POST', timeout=30000) as created_info:
                        tab.get_by_role('button', name='上传素材到本地服务', exact=True).click()
                    response = created_info.value
                    assert response.status == 201
                    created = response.json()['id']
                    request_key = response.request.headers['idempotency-key']
                    tab.get_by_text('上传中断，请重试以恢复进度。', exact=False).wait_for(timeout=30000)
                    tab.unroute('**/api/local/uploads/*', stop_patch)
                    return created, request_key
                first_id, first_key = prepare_shared(first)
                second_id, second_key = prepare_shared(second)
                assert first_id == second_id and first_key != second_key
                shared_data = variants[3].read_bytes()
                assert uploads.status(first_id, account_b)['offset'] == 0
                conflicts = []
                def race_patch(route):
                    if route.request.method != 'PATCH':
                        route.continue_()
                        return
                    assert route.request.headers['upload-offset'] == '0'
                    uploads.append(first_id, 0, shared_data, account_b)
                    upstream = route.fetch()
                    assert upstream.status == 409
                    assert upstream.json()['detail']['code'] == 'OFFSET_CONFLICT'
                    conflicts.append(True)
                    route.fulfill(response=upstream)
                second.route('**/api/local/uploads/*', race_patch)
                second.get_by_role('button', name='上传素材到本地服务', exact=True).click()
                second.get_by_text('素材已上传并通过格式检查。', exact=False).wait_for(timeout=30000)
                second.unroute('**/api/local/uploads/*', race_patch)
                assert len(conflicts) == 1 and uploads.status(first_id, account_b)['state'] == 'COMPLETE'
                first.bring_to_front()
                first.get_by_role('button', name='上传素材到本地服务', exact=True).click()
                first.get_by_text('素材已上传并通过格式检查。', exact=False).wait_for(timeout=30000)

                # A spurious conflict with no server-side progress must stop,
                # rather than enter an unbounded retry loop.
                third = coordinated.new_page()
                third.goto(base + '/', wait_until='domcontentloaded')
                third.locator('#topic').wait_for(timeout=15000)
                third_id, _ = prepare_shared(third)
                assert third_id != first_id
                spurious = []
                def no_progress(route):
                    if route.request.method != 'PATCH':
                        route.continue_()
                        return
                    spurious.append(True)
                    route.fulfill(status=409, content_type='application/json',
                                  body='{"detail":{"code":"OFFSET_CONFLICT"}}')
                third.route('**/api/local/uploads/*', no_progress)
                third.get_by_role('button', name='上传素材到本地服务', exact=True).click()
                third.get_by_text('上传偏移已变化，请重试以恢复进度。', exact=False).wait_for(timeout=30000)
                third.unroute('**/api/local/uploads/*', no_progress)
                assert len(spurious) == 1 and uploads.status(third_id, account_b)['offset'] == 0
                third.get_by_role('button', name='上传素材到本地服务', exact=True).click()
                third.get_by_text('素材已上传并通过格式检查。', exact=False).wait_for(timeout=30000)
                assert uploads.status(third_id, account_b)['state'] == 'COMPLETE'

                # Another tab can also finish before our queued PATCH arrives.
                fourth = coordinated.new_page()
                fourth.goto(base + '/', wait_until='domcontentloaded')
                fourth.locator('#topic').wait_for(timeout=15000)
                fourth_id, _ = prepare_shared(fourth)
                completed_races = []
                def already_complete(route):
                    if route.request.method != 'PATCH':
                        route.continue_()
                        return
                    uploads.append(fourth_id, 0, shared_data, account_b)
                    uploads.finish(fourth_id, validate=probe, owner_id=account_b)
                    upstream = route.fetch()
                    assert upstream.status == 409 and upstream.json()['detail']['code'] == 'UPLOAD_CLOSED'
                    completed_races.append(True)
                    route.fulfill(response=upstream)
                fourth.route('**/api/local/uploads/*', already_complete)
                fourth.get_by_role('button', name='上传素材到本地服务', exact=True).click()
                fourth.get_by_text('素材已上传并通过格式检查。', exact=False).wait_for(timeout=30000)
                fourth.unroute('**/api/local/uploads/*', already_complete)
                assert len(completed_races) == 1 and uploads.status(fourth_id, account_b)['state'] == 'COMPLETE'

                # Even continuously advancing competing writes have a finite
                # automatic retry budget; the next user retry can resume.
                fifth = coordinated.new_page()
                fifth.goto(base + '/', wait_until='domcontentloaded')
                fifth.locator('#topic').wait_for(timeout=15000)
                fifth_id, _ = prepare_shared(fifth)
                advancing = []
                def repeated_conflicts(route):
                    if route.request.method != 'PATCH':
                        route.continue_()
                        return
                    offset = uploads.status(fifth_id, account_b)['offset']
                    assert int(route.request.headers['upload-offset']) == offset
                    uploads.append(fifth_id, offset, shared_data[offset:offset + 1], account_b)
                    upstream = route.fetch()
                    assert upstream.status == 409 and upstream.json()['detail']['code'] == 'OFFSET_CONFLICT'
                    advancing.append(True)
                    route.fulfill(response=upstream)
                fifth.route('**/api/local/uploads/*', repeated_conflicts)
                fifth.get_by_role('button', name='上传素材到本地服务', exact=True).click()
                fifth.get_by_text('多个标签页正在上传，请稍后重试以恢复进度。', exact=False).wait_for(timeout=30000)
                fifth.unroute('**/api/local/uploads/*', repeated_conflicts)
                assert len(advancing) == 9 and uploads.status(fifth_id, account_b)['offset'] == 9
                fifth.get_by_role('button', name='上传素材到本地服务', exact=True).click()
                fifth.get_by_text('素材已上传并通过格式检查。', exact=False).wait_for(timeout=30000)
                assert uploads.status(fifth_id, account_b)['state'] == 'COMPLETE'
                coordinated.close()
                browser.close()
        finally:
            for process in (vite, api):
                stop_test_process(process)
            for stream in logs:
                stream.close()
    print(json.dumps({'ok': True, 'checks': ['missing_prefix_preserves_evidence', 'prefix_integrity_preserves_data', 'two_accounts_resume', 'same_name_different_bytes',
            'cross_tab_record_update', 'shared_record_removed_after_completion', 'legacy_owned_id', 'legacy_key_only',
            'old_api_digest_missing', 'storage_denied', 'deep_link_without_storage',
            'quota_failure', 'storage_read_failure', 'storage_read_fails_after_write', 'malformed_create_and_offset',
            'same_account_distinct_keys', 'automatic_offset_reconciliation', 'no_progress_conflict_stops',
            'already_completed_conflict', 'bounded_advancing_conflicts']},
            ensure_ascii=False))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
