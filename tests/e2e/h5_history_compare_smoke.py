"""End-to-end check for H5 revision comparison and per-version SRT download."""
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
sys.path.insert(0, str(Path(__file__).resolve().parent))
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
        sentences = [
            {'id': 's1', 'startMs': 0, 'endMs': 25000, 'text': '原片第一句内容'},
            {'id': 's2', 'startMs': 25000, 'endMs': 50000, 'text': '原片第二句保持不变'},
            {'id': 's3', 'startMs': 50000, 'endMs': 75000, 'text': '新增范围的第三句'},
        ]
        project = projects.create(sentences, [dict(s) for s in sentences], 75000, '', topic='对比测试', owner_id=owner_a)
        pid = project['id']
        projects.save(pid, project['intentId'], 0, 's1', 's2', [], 'contain', owner_id=owner_a)
        projects.save(pid, project['intentId'], 1, 's1', 's2', [{'cueId': 's1', 'text': '第二版改过的首句字幕'}],
                      'cover', style='bold', highlight_words=['改过'], owner_id=owner_a)
        projects.save(pid, project['intentId'], 2, 's2', 's3', [], 'cover', style='minimal', owner_id=owner_a)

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
                context = browser.new_context(viewport={'width': 390, 'height': 844}, accept_downloads=True)
                page = context.new_page()
                errors = []
                non_get_compare = []
                page.on('pageerror', lambda error: errors.append(str(error)))
                page.on('request', lambda req: non_get_compare.append((req.method, req.url))
                        if '/revisions' in req.url and req.method != 'GET' and not req.url.endswith('/revisions/restore') else None)

                page.goto(base + '/?project=' + pid, wait_until='domcontentloaded')
                page.locator('#invitation').fill(auth.issue_invitation(owner_a))
                page.get_by_role('button', name='登录', exact=True).click()
                page.locator('#topic').wait_for(timeout=15000)
                page.goto(base + '/?project=' + pid, wait_until='domcontentloaded')
                page.get_by_text('已恢复第 3 版', exact=False).wait_for(timeout=15000)

                page.get_by_text('版本历史', exact=True).click()
                compare_box = page.locator('.history-compare')
                expect(compare_box).to_be_visible()
                compare_box.locator('#compare-base').wait_for(state='visible')

                # 1. Compare two different ranges (v1 vs v3): removed, added and unchanged lines.
                page.locator('#compare-base').select_option('1')
                page.locator('#compare-target').select_option('3')
                expect(compare_box.locator('.compare-summary')).to_contain_text('字幕差异：1 条仅基准有、1 条仅对比有')
                expect(compare_box.locator('.compare-summary')).to_contain_text('另 1 条片内起止秒随范围变化')
                expect(compare_box.locator('.compare-row[data-diff="removed"]')).to_contain_text('原片第一句内容')
                expect(compare_box.locator('.compare-row[data-diff="added"]')).to_contain_text('新增范围的第三句')
                expect(compare_box.locator('.compare-row[data-diff="same"]')).to_contain_text('原片第二句保持不变')
                expect(compare_box.locator('.compare-meta')).to_contain_text('片段范围：')
                expect(compare_box.locator('.compare-meta')).to_contain_text('00:00—00:50 → 00:25—01:15')

                # 2. Compare v1 vs v2: caption text override, layout, style and highlight changes.
                page.locator('#compare-target').select_option('2')
                expect(compare_box.locator('.compare-summary')).to_contain_text('1 处文本修改')
                changed = compare_box.locator('.compare-row[data-diff="changed"]')
                expect(changed).to_contain_text('原片第一句内容')
                expect(changed).to_contain_text('第二版改过的首句字幕')
                meta_text = compare_box.locator('.compare-meta').inner_text()
                for expected in ('画面构图：完整画面，留边 → 居中裁切', '字幕样式：标准白字 → 醒目加粗', '关键词高亮：无 → 改过'):
                    assert expected in meta_text, (expected, meta_text)

                # 3. Identical comparison shows explicit no-change status.
                page.locator('#compare-base').select_option('2')
                expect(compare_box.locator('.compare-meta')).to_contain_text('片段范围、构图、字幕样式和高亮设置一致')
                expect(compare_box.locator('.compare-summary')).to_contain_text('字幕差异：字幕文本一致')

                # 4. Download real SRT content for historical revisions without restoring them.
                page.locator('#compare-base').select_option('1')
                page.locator('#compare-target').select_option('3')
                with page.expect_download(timeout=15000) as download_info:
                    compare_box.get_by_role('button', name='下载第 1 版字幕', exact=True).click()
                download = download_info.value
                assert download.suggested_filename == 'cutflow-v1.srt', download.suggested_filename
                srt_v1 = Path(download.path()).read_text(encoding='utf-8')
                assert '原片第一句内容' in srt_v1 and '第二版改过的首句字幕' not in srt_v1

                page.locator('#compare-base').select_option('1')
                page.locator('#compare-target').select_option('2')
                with page.expect_download(timeout=15000) as download_info:
                    compare_box.get_by_role('button', name='下载第 2 版字幕', exact=True).click()
                download2 = download_info.value
                assert download2.suggested_filename == 'cutflow-v2.srt'
                srt_v2 = Path(download2.path()).read_text(encoding='utf-8')
                assert '第二版改过的首句字幕' in srt_v2

                # 5. Server failure must not download an error body as a subtitle file.
                page.route('**/revisions/1/subtitles.srt',
                           lambda route: route.fulfill(status=409, content_type='application/json', body='{"detail":{"code":"SUBTITLE_UNAVAILABLE"}}'))
                page.evaluate("window.__downloadsSeen = 0")
                page.get_by_role('button', name='下载第 1 版字幕', exact=True).click()
                expect(compare_box.get_by_text('未生成下载文件', exact=False)).to_be_visible(timeout=15000)
                expect(compare_box.get_by_role('button', name='下载第 1 版字幕', exact=True)).to_be_enabled()
                page.unroute('**/revisions/1/subtitles.srt')

                # 6. Restore confirmation names unsaved caption edits; restoration is an explicit action.
                page.locator('#caption-s1').fill('未保存的本页字幕改动')
                dialogs = []
                page.on('dialog', lambda d: (dialogs.append(d.message), d.accept()))
                page.locator('#history-revision').select_option('1')
                page.get_by_role('button', name='还原为新版本', exact=True).click()
                page.get_by_text('已将第 1 版还原为第 4 版', exact=False).wait_for(timeout=15000)
                expect(page.locator('#caption-s1')).to_have_value('原片第一句内容')
                assert dialogs and '当前未保存的字幕/选段修改会被替换' in dialogs[-1], dialogs
                assert projects.get_project(pid, owner_a)['revision'] == 4
                assert not non_get_compare, non_get_compare

                # 7. Another account cannot fetch this project's history or SRT.
                other = browser.new_context(viewport={'width': 390, 'height': 844})
                tab_b = other.new_page()
                tab_b.goto(base + '/', wait_until='domcontentloaded')
                tab_b.locator('#invitation').fill(auth.issue_invitation(owner_b))
                tab_b.get_by_role('button', name='登录', exact=True).click()
                tab_b.locator('#topic').wait_for(timeout=15000)
                denied_srt = other.request.get(base + f'/api/local/projects/{pid}/revisions/1/subtitles.srt')
                denied_rev = other.request.get(base + f'/api/local/projects/{pid}/revisions/1')
                assert denied_srt.status == 404 and denied_rev.status == 404, (denied_srt.status, denied_rev.status)
                other.close()
                assert not errors, errors
                context.close()
                browser.close()
        finally:
            for process in (vite, api):
                stop_test_process(process)
            for stream in logs:
                stream.close()
    print(json.dumps({'ok': True, 'checks': ['range_diff', 'style_and_text_diff', 'identical_summary', 'historical_srt_download',
                                              'srt_failure_no_file', 'unsaved_restore_confirm', 'cross_account_isolation']}, ensure_ascii=False))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
