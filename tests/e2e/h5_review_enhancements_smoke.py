"""Playwright smoke test for draft-vs-saved compare, candidate compare/queue playback and export subtitle preview."""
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
sys.path.insert(0, str(Path(__file__).resolve().parent))
from auth_store import AuthStore
from instance_identity import bind, components
from local_jobs import LocalJobs
from local_revisions import LocalRevisions
from local_uploads import LocalUploads
from h5_deep_link_smoke import free_port, port_free, stop_test_process, wait_http
from workers.media.render_profile import RENDER_VERSION


def make_source(path: Path, duration: float = 66.0) -> Path:
    subprocess.run(['ffmpeg', '-v', 'error', '-y', '-f', 'lavfi', '-i', f'testsrc2=size=320x240:rate=15:duration={duration}',
                    '-f', 'lavfi', '-i', f'sine=frequency=440:duration={duration}',
                    '-c:v', 'libx264', '-preset', 'ultrafast', '-b:v', '180k', '-pix_fmt', 'yuv420p',
                    '-c:a', 'aac', '-b:a', '32k', '-movflags', '+faststart', str(path)], check=True)
    return path


def seed_upload(uploads: LocalUploads, source: Path, owner_id: str, key: str) -> str:
    data = source.read_bytes()
    upload_id = uploads.create(len(data), hashlib.sha256(data).hexdigest(), key, owner_id)
    offset = 0
    while offset < len(data):
        chunk = data[offset:offset + 262144]
        offset = uploads.append(upload_id, offset, chunk, owner_id)
    uploads.finish(upload_id, owner_id=owner_id)
    return upload_id


def seed_preview(jobs: LocalJobs, artifacts: Path, source: Path, project: dict, document: dict, owner_id: str) -> str:
    job_id = jobs.create('preview', {
        'projectId': project['id'], 'intentId': project['intentId'], 'revision': 1,
        'source': str(source), 'document': document, 'renderVersion': RENDER_VERSION,
    }, owner_id=owner_id)
    claim = jobs.claim(kind='preview')
    assert claim and claim['id'] == job_id
    name = f"{job_id}-{claim['token']}.mp4"
    (artifacts / name).write_bytes(source.read_bytes()[:4096])
    assert jobs.finish(job_id, claim['token'], {
        'artifact': name, 'projectId': project['id'], 'revision': 1, 'renderVersion': RENDER_VERSION,
    })
    return job_id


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
        source = make_source(root / 'source.mp4', duration=190.0)
        upload_id = seed_upload(uploads, source, owner_a, 'upload-main')

        # Project 1: 3 candidates with distinct ranges and keyword hits, plus a draft revision.
        sentences = [
            {'id': f's{i + 1}', 'startMs': i * 10000, 'endMs': (i + 1) * 10000, 'text': text}
            for i, text in enumerate([
                '今天介绍窗边布光的完整准备过程', '先把窗帘拉开让自然光进来', '调整台灯的角度避免直射镜头',
                '阳光穿过纱帘落在桌面上', '这一段检查麦克风的位置', '接下来看墙面的反光情况',
                '光比太强时加一点柔光纸', '回到窗边观察阴影边缘', '阳光在地面形成温暖色块',
                '现在测试不同色温的效果', '相机白平衡设为自动档', '总结三个最常见的布光误区',
                '阳光充足时适当降低曝光', '最后整理今天的拍摄笔记', '查看回放确认画面没有过曝',
                '把反光板移到侧面补光', '检查三脚架是否锁紧', '阳光斜射时调整白平衡',
            ])
        ]
        proj1 = projects.create(sentences, [dict(s) for s in sentences], 180000, '阳光',
                                topic='窗边阳光', target_sec=30, upload_id=upload_id, owner_id=owner_a)
        projects.save(proj1['id'], proj1['intentId'], 0, 's1', 's4', [{'cueId': 's1', 'text': '已保存的第一句字幕'}],
                      'contain', owner_id=owner_a)

        # Project 2: saved captions include long and short duration rows for export preview table.
        long_text = '这是一段非常非常长的字幕用来测试超过四十八个宽度单位之后会不会提示缩字换行预警'
        short_text = '短句一闪而过'
        exp_sentences = [
            {'id': 's1', 'startMs': 0, 'endMs': 25000, 'text': '第一句正常长度的字幕'},
            {'id': 's2', 'startMs': 25000, 'endMs': 50000, 'text': '第二句正常字幕'},
            {'id': 's3', 'startMs': 50000, 'endMs': 65000, 'text': '第三句字幕'},
        ]
        proj2 = projects.create(exp_sentences, [dict(s) for s in exp_sentences], 65000, '',
                                topic='导出预览测试', upload_id=upload_id, owner_id=owner_a)
        # Craft valid edit with one short slice, one long caption and normal captions via save.
        overrides2 = [{'cueId': 's1', 'text': long_text}]
        doc2 = projects.save(proj2['id'], proj2['intentId'], 0, 's1', 's3', overrides2, 'contain', owner_id=owner_a)
        # Inject a short relative interval on a separate test via direct revision document to test render_spec guard:
        # Instead use a caption whose end-start is < 0.8s by creating a tiny sentence in project 3.
        tiny_sentences = [
            {'id': 's1', 'startMs': 0, 'endMs': 30000, 'text': '前段完整字幕'},
            {'id': 's2', 'startMs': 30000, 'endMs': 30400, 'text': short_text},
            {'id': 's3', 'startMs': 30400, 'endMs': 60000, 'text': long_text},
        ]
        proj3 = projects.create(tiny_sentences, [dict(s) for s in tiny_sentences], 60000, '',
                                topic='长短字幕预警', upload_id=upload_id, owner_id=owner_a)
        doc3 = projects.save(proj3['id'], proj3['intentId'], 0, 's1', 's3',
                             [{'cueId': 's3', 'text': long_text}], 'cover', style='bold', owner_id=owner_a)
        preview3 = seed_preview(jobs, artifacts, source, proj3, doc3, owner_a)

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
        checks: list[str] = []
        try:
            wait_http('http://127.0.0.1:8000/health', api)
            wait_http(base + '/', vite)
            with sync_playwright() as playwright:
                browser = playwright.chromium.launch(headless=True)
                context = browser.new_context(viewport={'width': 390, 'height': 844})
                page = context.new_page()
                errors = []
                page.on('pageerror', lambda error: errors.append(str(error)))
                dialogs = []
                def on_dialog(d):
                    dialogs.append(d.message)
                    d.accept()
                page.on('dialog', on_dialog)
                page.goto(base + '/', wait_until='domcontentloaded')
                page.locator('#invitation').fill(auth.issue_invitation(owner_a))
                page.get_by_role('button', name='登录', exact=True).click()
                page.locator('#topic').wait_for(timeout=15000)

                def open_project(pid, revision):
                    page.goto(base + '/?project=' + pid, wait_until='domcontentloaded')
                    page.get_by_text(f'已恢复第 {revision} 版', exact=False).wait_for(timeout=15000)

                # --- 2. Candidate compare and real sequential playback ---
                open_project(proj1['id'], 1)
                assert page.locator('#keyword').input_value() == '阳光'
                page.locator('#transcript').evaluate('el => el.removeAttribute("readonly")')
                def augment_plan(route):
                    upstream = route.fetch()
                    body = upstream.json()
                    extra = dict(body['candidates'][0])
                    extra.update({'inMs': 120000, 'outMs': 150000, 'firstSentenceId': 's13', 'lastSentenceId': 's15'})
                    body['candidates'].append(extra)
                    headers = {k: v for k, v in upstream.headers.items() if k.lower() not in ('content-length', 'content-encoding')}
                    route.fulfill(status=upstream.status, headers=headers, content_type='application/json',
                                  body=json.dumps(body, ensure_ascii=False))
                page.route('**/api/local/plan', augment_plan)
                page.get_by_role('button', name='查找候选片段').click()
                page.locator('.candidate').first.wait_for(timeout=15000)
                page.unroute('**/api/local/plan', augment_plan)
                card_count = page.locator('.candidate').count()
                assert card_count >= 4, f'expected >=4 candidates, got {card_count}'
                for i in range(4):
                    page.locator('.candidate').nth(i).get_by_role('button', name='加入对比').click()
                expect(page.locator('.candidate-compare-card')).to_have_count(3)
                expect(page.locator('.candidate-compare')).to_contain_text('最多同时对比 3 个候选')
                assert '命中（原文预览）' in page.locator('.candidate-compare-grid').inner_text()
                checks.append('candidate_compare_limit_and_keyword')

                # Single playback of one candidate
                first_cmp = page.locator('.candidate-compare-card').first
                expected_start = float(page.evaluate("() => 60"))
                # Read exact start from the compare card's "原片范围：MM:SS—..." text.
                range_text = first_cmp.locator('.candidate-facts li').first.inner_text()
                mm, ss = range_text.split('：')[1].split('—')[0].strip().split(':')
                expected_start = int(mm) * 60 + int(ss)
                first_cmp.get_by_role('button', name='单独回听此候选').click()
                page.wait_for_timeout(300)
                st1 = page.evaluate("({t: document.querySelector('video.player').currentTime, paused: document.querySelector('video.player').paused})")
                assert not st1['paused'] and expected_start <= st1['t'] < expected_start + 3, (expected_start, st1)

                # Sequential queue playback advances from candidate 1 to candidate 2
                page.evaluate("document.querySelector('video.player').playbackRate = 16")
                page.get_by_role('button', name='按顺序连播对比').click()
                expect(page.locator('.candidate-compare-card').first).to_have_attribute('data-playing', 'true')
                page.wait_for_function("() => document.querySelector('.candidate-compare-card[data-playing=\"true\"]')?.innerText.includes('对比第 2 项')", timeout=20000)
                st2 = page.evaluate("({t: document.querySelector('video.player').currentTime, rate: document.querySelector('video.player').playbackRate})")
                assert st2['t'] >= 60, st2
                page.get_by_role('button', name='停止对比连播').click()
                expect(page.get_by_text('已停止对比连播', exact=False)).to_be_visible()
                # Restore playback rate and seek to start for cleanliness.
                page.evaluate("const v = document.querySelector('video.player'); v.playbackRate = 1; v.pause();")
                page.locator('.candidate-compare').get_by_role('button', name='清空对比').click()
                expect(page.locator('.candidate-compare')).to_have_count(0)
                checks.append('candidate_queue_real_playback')
                # Input change also clears comparison automatically.
                for i in range(2):
                    page.locator('.candidate').nth(i).get_by_role('button', name='加入对比').click()
                expect(page.locator('.candidate-compare-card')).to_have_count(2)
                page.locator('#keyword').evaluate('el => el.removeAttribute("readonly")')
                page.locator('#keyword').fill('阳光新词')
                expect(page.locator('.candidate-compare')).to_have_count(0)
                checks.append('candidate_compare_reset_on_input_change')

                # --- 1. Draft vs saved revision comparison ---
                open_project(proj1['id'], 1)
                page.get_by_text('版本历史', exact=True).click()
                page.locator('#compare-base').select_option('1')
                page.locator('#compare-target').select_option('-1')
                page.locator('#caption-s1').fill('草稿里刚改好的新字幕')
                page.locator('#caption-s10').fill('范围外修改的句子')
                page.locator('#layout').select_option('cover')
                compare_box = page.locator('.history-compare')
                expect(compare_box.locator('.draft-notice')).to_contain_text('当前草稿包含尚未保存的内容')
                expect(compare_box.locator('.draft-notice')).to_contain_text('未保存的字幕文本改动：1 句（s1）')
                expect(compare_box.locator('.draft-notice')).to_contain_text('1 条选段范围外的修改不会包含在本次保存中')
                expect(compare_box.locator('.compare-row[data-diff="changed"]').first).to_contain_text('已保存的第一句字幕')
                expect(compare_box.locator('.compare-row[data-diff="changed"]').first).to_contain_text('草稿里刚改好的新字幕')
                expect(compare_box.locator('.compare-meta')).to_contain_text('完整画面，留边 → 居中裁切')
                # Draft has no SRT download button; saved base still does.
                assert compare_box.get_by_role('button', name='下载第 1 版字幕', exact=True).count() == 1
                assert compare_box.locator('.compare-side').filter(has_text='对比草稿').count() >= 1
                rev_before = projects.get_project(proj1['id'], owner_a)['revision']
                assert rev_before == 1
                checks.append('draft_vs_saved_compare_and_unsaved_list')

                # --- 3. Export subtitle preview table from saved revision ---
                open_project(proj3['id'], 1)
                page.get_by_text('第 1 版样片已就绪。', exact=False).wait_for(timeout=20000)
                preview_box = page.locator('.export-subtitle-preview')
                expect(preview_box).to_be_visible()
                expect(preview_box.locator('.subtitle-preview-table tbody tr')).to_have_count(3)
                expect(preview_box.locator('.export-preview-summary')).to_contain_text('共 3 行硬字幕')
                warn_rows = preview_box.locator('tr[data-warning="warn"]')
                assert warn_rows.count() == 2, warn_rows.all_inner_texts()
                expect(preview_box).to_contain_text('阅读时长偏短')
                expect(preview_box).to_contain_text('长字幕：')
                expect(preview_box.locator('tr[data-warning="ok"]')).to_contain_text('前段完整字幕')

                # Unsaved edit warns it won't be exported and disables export.
                page.locator('#caption-s1').fill('未保存的导出草稿')
                expect(preview_box).to_contain_text('当前页面有未保存修改，不会进入本次导出')
                assert page.get_by_role('button', name='确认并导出', exact=True).is_disabled()
                expect(preview_box.locator('tbody tr').first).to_contain_text('前段完整字幕')
                page.locator('#caption-s1').fill('前段完整字幕')
                expect(preview_box).not_to_contain_text('当前页面有未保存修改')
                expect(preview_box).to_contain_text('请刷新项目或重新生成当前版本样片')
                # Refresh the project to re-confirm current preview and enable export.
                open_project(proj3['id'], 1)
                page.get_by_text('第 1 版样片已就绪。', exact=False).wait_for(timeout=20000)

                # Confirm export with preview table summary in dialog; submit to real API (202).
                dialogs.clear()
                with page.expect_response(lambda r: r.url.endswith('/exports') and r.request.method == 'POST', timeout=20000) as resp_info:
                    page.get_by_role('button', name='确认并导出', exact=True).click()
                assert resp_info.value.status == 202, resp_info.value.status
                assert dialogs and '硬字幕预览：共 3 行，2 行有换行/时长预警' in dialogs[-1], dialogs
                checks.append('export_preview_table_and_confirm')

                assert not errors, errors
                context.close()
                browser.close()
        finally:
            for process in (vite, api):
                stop_test_process(process)
            for stream in logs:
                stream.close()
    print(json.dumps({'ok': True, 'checks': checks}, ensure_ascii=False))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
