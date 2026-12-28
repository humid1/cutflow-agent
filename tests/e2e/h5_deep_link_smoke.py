"""Optional Playwright smoke check for H5 deep links and job status messages.

Requires a Python environment with Playwright and installed Chromium. The API is run
with the project's .venv Python; seed data and assertions use the current interpreter.
"""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import socket
import sqlite3
import subprocess
import sys
import tempfile
import time
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / 'apps' / 'api'))
sys.path.insert(0, str(ROOT))
from local_jobs import LocalJobs
from local_revisions import LocalRevisions
from local_uploads import LocalUploads
from instance_identity import bind, components
from workers.media.render_profile import RENDER_VERSION


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(('127.0.0.1', 0))
        return sock.getsockname()[1]


def port_free(port: int) -> bool:
    with socket.socket() as sock:
        return sock.connect_ex(('127.0.0.1', port)) != 0


def stop_test_process(process: subprocess.Popen) -> None:
    # On Windows the venv launcher may have a child holding test log handles.
    if os.name == 'nt' and process.poll() is None:
        subprocess.run(['taskkill', '/PID', str(process.pid), '/T', '/F'],
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False)
    elif process.poll() is None:
        process.terminate()
    try:
        process.wait(timeout=5)
    except subprocess.TimeoutExpired:
        process.kill()
        process.wait(timeout=5)


def wait_http(url: str, process: subprocess.Popen, timeout: float = 20.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if process.poll() is not None:
            raise RuntimeError(f'Service exited early: {url}')
        try:
            with urllib.request.urlopen(url, timeout=1) as response:
                if response.status == 200:
                    return
        except Exception:
            time.sleep(0.1)
    raise RuntimeError(f'Service did not become ready: {url}')


def seed(root: Path):
    uploads = LocalUploads(root / 'uploads')
    data = b'synthetic-video-placeholder'
    upload = uploads.create(len(data), hashlib.sha256(data).hexdigest(), request_key='smoke-upload')
    uploads.append(upload, 0, data)
    source = uploads.finish(upload)
    revisions = LocalRevisions(root / 'projects.sqlite')
    sentences = [
        {'id': 's1', 'startMs': 0, 'endMs': 45000, 'text': '阴天的窗边布光很柔和。'},
        {'id': 's2', 'startMs': 45000, 'endMs': 60000, 'text': '最后检查阴影。'},
    ]
    cues = [dict(item) for item in sentences]
    project = revisions.create(sentences, cues, 60000, '阴天', request_key='smoke-project',
                               topic='窗边布光', target_sec=45, upload_id=upload)
    document = revisions.save(project['id'], project['intentId'], 0, 's1', 's2', [], 'contain')
    jobs = LocalJobs(root / 'jobs.sqlite')
    base_payload = {'projectId': project['id'], 'intentId': project['intentId'], 'revision': 1,
                    'source': str(source), 'document': document, 'renderVersion': RENDER_VERSION}
    preview = jobs.create('preview', dict(base_payload), trace_id='a' * 32)
    claim = jobs.claim(kind='preview')
    assert claim and claim['id'] == preview
    assert jobs.set_stage(preview, claim['token'], 'render')
    assert jobs.fail(preview, claim['token'], 'render', retryable=True)
    with jobs.connect() as db:
        db.execute('UPDATE jobs SET available_at=0 WHERE id=?', (preview,))
    claim = jobs.claim(kind='preview')
    assert claim and claim['id'] == preview and claim['attempt'] == 2
    assert jobs.set_stage(preview, claim['token'], 'render')
    export = jobs.create('export', dict(base_payload), trace_id='b' * 32)
    claim = jobs.claim(kind='export')
    assert claim and claim['id'] == export
    assert jobs.fail(export, claim['token'], 'render', retryable=False, code='RENDER_VERSION_MISMATCH')
    analysis = jobs.create('analyze', {
        'source': str(source), 'model': str(root / 'model'), 'uploadId': upload,
        'topic': '窗边布光', 'targetSec': 45, 'requiredKeyword': '阴天',
    }, trace_id='c' * 32)
    claim = jobs.claim(kind='analyze')
    assert claim and claim['id'] == analysis
    analysis_result = {
        'media': {'durationMs': 60000},
        'transcript': {'sentences': sentences},
        'candidates': [{
            'firstSentenceId': 's1', 'lastSentenceId': 's2', 'inMs': 0, 'outMs': 45000,
            'reason': '原文依据', 'evidenceSentenceIds': ['s1'], 'warnings': [],
            'topicEvidenceSentenceIds': ['s1'], 'keywordEvidenceSentenceIds': ['s1'], 'topicMatch': 'exact',
        }],
        'diagnostics': None,
        'ranking': {'mode': 'rules'},
        'warnings': [],
    }
    assert jobs.finish(analysis, claim['token'], analysis_result)

    # A real HEVC/H.265 file (SDR) to trigger import rejection and FFmpeg guidance in Chromium.
    hevc_path = root / 'hevc-sample.mp4'
    subprocess.run(['ffmpeg', '-v', 'error', '-y',
                    '-f', 'lavfi', '-i', 'testsrc2=s=320x180:r=10:d=61',
                    '-f', 'lavfi', '-i', 'sine=duration=61',
                    '-c:v', 'libx265', '-preset', 'ultrafast',
                    '-x265-params', 'pools=1:frame-threads=1:log-level=error', '-c:a', 'aac', str(hevc_path)],
                   check=True, capture_output=True, timeout=120)

    def make_project_with_revision(key):
        p = revisions.create(sentences, cues, 60000, '阴天', request_key='smoke-' + key,
                             topic='窗边布光', target_sec=45, upload_id=upload)
        doc = revisions.save(p['id'], p['intentId'], 0, 's1', 's2', [], 'contain')
        payload = dict(base_payload, projectId=p['id'], intentId=p['intentId'], revision=1, document=doc)
        return p, doc, payload

    # Old successful preview (renderVersionCompatible=false on restore).
    p_stale, _, stale_payload = make_project_with_revision('stale-preview')
    stale_preview = jobs.create('preview', stale_payload)
    claim = jobs.claim(kind='preview')
    assert claim and claim['id'] == stale_preview
    stale_name = f"{stale_preview}-{claim['token']}.mp4"
    (root / 'artifacts' / stale_name).write_bytes(b'old-preview-placeholder')
    assert jobs.finish(stale_preview, claim['token'], {
        'artifact': stale_name, 'projectId': p_stale['id'], 'revision': 1, 'renderVersion': 'portrait-v1'})
    stale_export = jobs.create('export', stale_payload)
    claim = jobs.claim(kind='export')
    assert claim and claim['id'] == stale_export
    stale_export_name = f"{stale_export}-{claim['token']}.mp4"
    (root / 'artifacts' / stale_export_name).write_bytes(b'old-export-placeholder')
    assert jobs.finish(stale_export, claim['token'], {
        'artifact': stale_export_name, 'projectId': p_stale['id'], 'revision': 1, 'renderVersion': 'portrait-v1'})

    # Initially current preview; upgraded to an old renderVersion after page load to test PREVIEW_VERSION_MISMATCH.
    p_upgrade, _, up_payload = make_project_with_revision('upgrade-preview')
    up_preview = jobs.create('preview', up_payload)
    claim = jobs.claim(kind='preview')
    assert claim and claim['id'] == up_preview
    up_name = f"{up_preview}-{claim['token']}.mp4"
    (root / 'artifacts' / up_name).write_bytes(b'current-preview-placeholder')
    assert jobs.finish(up_preview, claim['token'], {
        'artifact': up_name, 'projectId': p_upgrade['id'], 'revision': 1, 'renderVersion': RENDER_VERSION})

    # Separate clean preview for caption style/highlight checks (untouched by mismatch tests).
    p_style, _, style_payload = make_project_with_revision('style-preview')
    style_preview = jobs.create('preview', style_payload)
    claim = jobs.claim(kind='preview')
    assert claim and claim['id'] == style_preview
    style_name = f"{style_preview}-{claim['token']}.mp4"
    (root / 'artifacts' / style_name).write_bytes(b'style-preview-placeholder')
    assert jobs.finish(style_preview, claim['token'], {
        'artifact': style_name, 'projectId': p_style['id'], 'revision': 1, 'renderVersion': RENDER_VERSION})

    # Reproduce a lost retry response across an upgrade using a real legacy-format request record.
    p_retry, _, retry_payload = make_project_with_revision('retry-upgrade')
    retry_payload['renderVersion'] = 'portrait-v2'
    retry_original = jobs.create('preview', retry_payload)
    assert jobs.cancel(retry_original)

    return {'project': project['id'], 'preview': preview, 'export': export, 'analysis': analysis,
            'hevcPath': str(hevc_path), 'styleProject': p_style['id'],
            'staleProject': p_stale['id'], 'stalePreview': stale_preview,
            'upgradeProject': p_upgrade['id'], 'upgradePreview': up_preview,
            'retryProject': p_retry['id'], 'retryOriginal': retry_original}


def main() -> int:
    try:
        from playwright.sync_api import sync_playwright
    except ImportError as exc:
        raise SystemExit('Playwright is required: pip install playwright && playwright install chromium') from exc
    api_python = ROOT / '.venv' / 'Scripts' / 'python.exe'
    if not api_python.is_file():
        api_python = Path(sys.executable)
    if not port_free(8000):
        raise SystemExit('API port 8000 is already in use; stop the existing service first.')
    vite_port = free_port()
    node = shutil.which('node') or 'node'
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        artifacts = root / 'artifacts'
        artifacts.mkdir()
        ids = seed(root)
        instance_id = bind(components(root / 'projects.sqlite', root / 'jobs.sqlite', root / 'uploads', artifacts))
        env = {key: value for key, value in os.environ.items()
               if not key.startswith('CUTFLOW_') and key != 'PYTHONPATH'}
        env.update({
            'CUTFLOW_LOCAL_DB': str(root / 'projects.sqlite'),
            'CUTFLOW_JOBS_DB': str(root / 'jobs.sqlite'),
            'CUTFLOW_UPLOAD_DIR': str(root / 'uploads'),
            'CUTFLOW_ARTIFACT_DIR': str(artifacts),
            'CUTFLOW_INSTANCE_ID': instance_id,
        })
        api_log = (root / 'api.log').open('w', encoding='utf-8')
        vite_log = (root / 'vite.log').open('w', encoding='utf-8')
        api = subprocess.Popen([str(api_python), '-m', 'uvicorn', 'apps.api.main:app', '--host', '127.0.0.1',
                                '--port', '8000', '--log-level', 'warning'], cwd=ROOT, env=env,
                               stdout=api_log, stderr=subprocess.STDOUT)
        vite = subprocess.Popen([node, str(ROOT / 'apps/h5/node_modules/vite/bin/vite.js'),
                                 '--host', '127.0.0.1', '--port', str(vite_port), '--strictPort'],
                                cwd=ROOT / 'apps/h5', env=env, stdout=vite_log, stderr=subprocess.STDOUT)
        base = f'http://127.0.0.1:{vite_port}'
        checks = []
        try:
            wait_http('http://127.0.0.1:8000/health', api)
            wait_http(base + '/', vite)
            with sync_playwright() as playwright:
                browser = playwright.chromium.launch(headless=True)
                def open_page():
                    context = browser.new_context(viewport={'width': 390, 'height': 844})
                    page = context.new_page()
                    errors = []
                    page.on('pageerror', lambda error: errors.append(str(error)))
                    return context, page, errors

                context, page, errors = open_page()
                page.goto(f"{base}/p/{ids['project']}/edit", wait_until='domcontentloaded')
                page.wait_for_function("() => document.querySelector('#topic')?.value === '窗边布光'", timeout=15000)
                page.get_by_text('第 2 次尝试', exact=False).wait_for(timeout=15000)
                page.get_by_text('已耗时', exact=False).wait_for(timeout=15000)
                page.get_by_text('渲染器版本不匹配，请重新导出。', exact=False).wait_for(timeout=15000)
                assert f"project={ids['project']}" in page.url and '/p/' not in page.url, page.url
                assert not errors, errors
                checks.append('path_project_alias_attempt_elapsed_export_error')
                context.close()

                context, page, errors = open_page()
                page.goto(f"{base}/?project={ids['project']}", wait_until='domcontentloaded')
                page.wait_for_function("() => document.querySelector('#topic')?.value === '窗边布光'", timeout=15000)
                assert f"project={ids['project']}" in page.url
                assert not errors, errors
                checks.append('query_project_deep_link')
                context.close()

                context, page, errors = open_page()
                page.goto(f"{base}/analysis/{ids['analysis']}", wait_until='domcontentloaded')
                page.get_by_text('任务已完成，主题：窗边布光', exact=False).wait_for(timeout=15000)
                assert f"analysis={ids['analysis']}" in page.url and '/analysis/' not in page.url, page.url
                assert not errors, errors
                checks.append('path_analysis_alias')
                context.close()

                # renderVersionCompatible=false for an old succeeded preview on restore.
                context, page, errors = open_page()
                page.goto(f"{base}/?project={ids['staleProject']}", wait_until='domcontentloaded')
                page.get_by_text('样片由旧版渲染配置生成，请重新生成。', exact=False).wait_for(timeout=15000)
                page.get_by_text('成片使用旧版渲染配置，可查看和下载', exact=False).wait_for(timeout=15000)
                page.get_by_role('link', name='下载第 1 版成片').wait_for(timeout=15000)
                assert page.get_by_role('button', name='确认并导出', exact=True).is_disabled()
                assert not errors, errors
                checks.append('stale_preview_blocked_historical_export_available')
                context.close()

                # The old API committed a retry but the browser lost the response.
                # Record the legacy hash with the actual browser request key, then
                # let the current API replay it and retry the failed successor.
                context, page, errors = open_page()
                intercepted = []
                def lose_old_retry(route):
                    if intercepted:
                        route.continue_()
                        return
                    request = route.request
                    key = request.headers['idempotency-key']
                    store = LocalJobs(root / 'jobs.sqlite')
                    original = ids['retryOriginal']
                    successor = store.retry(original, key, store.retry_source(original),
                        request_context={'confirmed': False, 'previewJobId': None, 'renderVersion': 'portrait-v2'})
                    claim = store.claim(kind='preview')
                    assert claim and claim['id'] == successor
                    assert store.fail(successor, claim['token'], 'render', code='RENDER_VERSION_MISMATCH')
                    assert store.acknowledge_stopped(successor, claim['token'])
                    intercepted.append((key, successor))
                    route.fulfill(status=503, content_type='application/json', body='{"detail":"lost response"}')
                page.route(f"**/api/local/jobs/{ids['retryOriginal']}/retry", lose_old_retry)
                page.goto(f"{base}/?project={ids['retryProject']}", wait_until='domcontentloaded')
                page.get_by_text('样片任务已取消。', exact=False).wait_for(timeout=15000)
                page.get_by_role('button', name='重试样片').click()
                page.get_by_text('重试结果未知，请再次点击重试。', exact=False).wait_for(timeout=15000)
                page.get_by_role('button', name='重试样片').click()
                page.get_by_text('渲染器版本不匹配，请重试或重新生成样片。', exact=False).wait_for(timeout=15000)
                page.get_by_role('button', name='重试样片').click()
                page.get_by_text('样片任务排队中', exact=False).wait_for(timeout=15000)
                store = LocalJobs(root / 'jobs.sqlite')
                with store.connect() as db:
                    row = db.execute('SELECT retry_job_id FROM job_retries WHERE original_job_id=?',
                                     (intercepted[0][1],)).fetchone()
                assert row is not None
                assert store.retry_source(row['retry_job_id'])['payload']['renderVersion'] == RENDER_VERSION
                assert not errors, errors
                checks.append('legacy_retry_lost_response_then_upgrade')
                context.close()

                # PREVIEW_VERSION_MISMATCH when confirming export after renderer upgrade.
                context, page, errors = open_page()
                page.on('dialog', lambda dialog: dialog.accept())
                page.goto(f"{base}/?project={ids['upgradeProject']}", wait_until='domcontentloaded')
                page.get_by_text('第 1 版样片已就绪。', exact=False).wait_for(timeout=15000)
                # Also verify the new SRT download button in a real browser.
                with page.expect_download(timeout=15000) as download_info:
                    page.get_by_role('button', name='下载当前版本字幕 (SRT)').click()
                download = download_info.value
                assert download.suggested_filename == 'cutflow-v1.srt', download.suggested_filename
                srt_body = Path(download.path()).read_text(encoding='utf-8')
                assert '阴天的窗边布光很柔和。' in srt_body and '00:00:00,000 --> 00:00:45,000' in srt_body, srt_body
                checks.append('srt_download_button')

                db = sqlite3.connect(root / 'jobs.sqlite')
                try:
                    row = db.execute('SELECT result FROM jobs WHERE id=?', (ids['upgradePreview'],)).fetchone()
                    result = json.loads(row[0])
                    result['renderVersion'] = 'portrait-v1'
                    db.execute('UPDATE jobs SET result=? WHERE id=?', (json.dumps(result), ids['upgradePreview']))
                    db.commit()
                finally:
                    db.close()
                page.get_by_role('button', name='确认并导出', exact=True).click()
                page.get_by_text('样片由旧版渲染配置生成，请重新生成并确认。', exact=False).wait_for(timeout=15000)
                assert not errors, errors
                checks.append('preview_version_mismatch_on_export')
                context.close()
                # Style preset and keyword highlight round-trip through /edit/validate.
                context, page, errors = open_page()
                page.goto(f"{base}/?project={ids['styleProject']}", wait_until='domcontentloaded')
                page.get_by_text('第 1 版样片已就绪。', exact=False).wait_for(timeout=15000)
                page.locator('#caption-style').select_option('bold')
                page.locator('#highlight-words').fill('布光, 柔和')
                page.get_by_role('button', name='校验当前片段', exact=True).click()
                page.get_by_text('校验通过 · ', exact=False).wait_for(timeout=15000)
                # Editing style/highlight invalidates the current preview and disables export.
                export_button = page.get_by_role('button', name='确认并导出', exact=True)
                export_button.wait_for(timeout=15000)
                assert export_button.is_disabled(), 'export should be disabled after unsaved style change'
                assert not errors, errors
                checks.append('caption_style_and_highlight_validation')
                context.close()

                # HEVC rejection shows local FFmpeg conversion guidance in a real browser.
                context, page, errors = open_page()
                page.on('dialog', lambda dialog: dialog.accept())
                page.goto(base + '/', wait_until='domcontentloaded')
                page.locator('#video-file').set_input_files(ids['hevcPath'])
                page.get_by_text('上传素材到本地服务', exact=False).wait_for(timeout=15000)
                page.locator('label.consent input[type="checkbox"]').first.check()
                page.get_by_role('button', name='上传素材到本地服务', exact=True).click()
                guide_box = page.get_by_label('FFmpeg 一键转码命令')
                guide_box.wait_for(timeout=30000)
                command_text = guide_box.input_value()
                assert '-c:v libx264' in command_text and 'input.mp4' in command_text and 'cutflow-input.mp4' in command_text, command_text
                page.get_by_text('请转为 H.264 视频和 AAC 音频后重试。', exact=False).wait_for(timeout=15000)
                assert not errors, errors
                checks.append('hevc_rejection_ffmpeg_guidance')
                context.close()
                browser.close()
        finally:
            for process in (vite, api):
                stop_test_process(process)
            api_log.close()
            vite_log.close()
    print(json.dumps({'ok': True, 'checks': checks, **ids}, ensure_ascii=False))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
