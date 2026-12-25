import hashlib
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

EVALUATION = Path(__file__).parent / 'evaluation'
sys.path.insert(0, str(EVALUATION))
import device_acceptance  # noqa: E402


def fake_real_record(platform: str, case_verdict: str = 'PASS') -> dict:
    return {
        'platform': platform, 'deviceModel': 'iPhone 15 Pro' if platform == 'ios-safari' else 'Pixel 8' if platform == 'android-chrome' else 'PC Chrome',
        'osVersion': 'iOS 18.2' if platform == 'ios-safari' else 'Android 15' if platform == 'android-chrome' else 'Windows 11',
        'browserVersion': '18.2' if platform != 'desktop-chrome' else '131.0',
        'isPhysicalDevice': platform in device_acceptance.MOBILE_PLATFORMS,
        'network': 'Wi-Fi 100Mbps', 'build': 'commit-abc123', 'configSummary': 'renderVersion=portrait-v3',
        'expected': '达到 T 用例规定的预期行为', 'observed': '实际观察与预期一致',
        'evidenceFiles': [], 'conclusion': '实测符合预期', 'tester': 'qa1', 'retestReviewer': 'qa2',
        'date': '2026-12-24', 'syntheticDataUsed': False, 'caseVerdict': case_verdict,
    }


def populate_bundle(root: Path):
    device_acceptance.create_template(root, 'commit-abc123', sample_code='clip-A')
    manifest_path = root / 'acceptance_manifest.json'
    manifest = json.loads(manifest_path.read_text(encoding='utf-8'))
    for cid, case in manifest['cases'].items():
        case['verdict'] = 'PASS'
        case['sampleCode'] = 'clip-A'
        platforms = list(device_acceptance.REQUIRED_PLATFORMS.get(cid, ('desktop-chrome',)))
        case['records'] = []
        for platform in platforms:
            rel = f'evidence/{cid}-{platform}.log'
            file_path = root / rel
            file_path.write_text(f'real test log for {cid} on {platform}', encoding='utf-8')
            filled = fake_real_record(platform)
            filled['evidenceFiles'] = [{'path': rel, 'sha256': device_acceptance.sha256_file(file_path)}]
            case['records'].append(filled)
    manifest_path.write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding='utf-8')
    return manifest_path


class DeviceAcceptanceTest(unittest.TestCase):
    def test_redirected_json_and_errors_are_utf8_under_legacy_codepage(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / '中文资料'
            env = {**os.environ, 'PYTHONIOENCODING': 'cp1252'}
            created = subprocess.run([sys.executable, str(EVALUATION / 'device_acceptance.py'), 'init',
                                      '--bundle-dir', str(root), '--build', '版本一'], capture_output=True, env=env)
            self.assertEqual(created.returncode, 0, created.stderr.decode('utf-8', errors='strict'))
            output = json.loads(created.stdout.decode('utf-8', errors='strict'))
            self.assertIn('中文资料', output['manifest'])
            missing = subprocess.run([sys.executable, str(EVALUATION / 'device_acceptance.py'), 'add-record',
                                      '--bundle-dir', str(root), '--case-id', 'T01', '--record',
                                      str(root / '缺少.json')], capture_output=True, env=env)
            self.assertNotEqual(missing.returncode, 0)
            self.assertIn('缺少.json', missing.stderr.decode('utf-8', errors='strict'))

    def test_empty_template_never_passes_and_complete_bundle_passes(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / 'bundle'
            device_acceptance.create_template(root, 'b1')
            empty = device_acceptance.verify_bundle(root)
            self.assertFalse(empty['all13CasesAccepted'])
            self.assertEqual(empty['acceptedCount'], 0)
            env = {**os.environ, 'PYTHONIOENCODING': 'cp1252'}
            proc = subprocess.run([sys.executable, str(EVALUATION / 'device_acceptance.py'), 'verify',
                                   '--bundle-dir', str(root)], capture_output=True, env=env)
            self.assertEqual(proc.returncode, 1)
            failed_report = json.loads(proc.stdout.decode('utf-8', errors='strict'))
            self.assertFalse(failed_report['all13CasesAccepted'])
            self.assertIn('脚本只核验', failed_report['scopeNotice'])
            self.assertEqual(proc.stderr, b'')

            populate_bundle(root)
            passed = device_acceptance.verify_bundle(root)
            self.assertTrue(passed['all13CasesAccepted'], passed)
            proc2 = subprocess.run([sys.executable, str(EVALUATION / 'device_acceptance.py'), 'verify',
                                    '--bundle-dir', str(root)], capture_output=True, env=env)
            self.assertEqual(proc2.returncode, 0, proc2.stderr)
            passed_report = json.loads(proc2.stdout.decode('utf-8', errors='strict'))
            self.assertTrue(passed_report['all13CasesAccepted'])
            self.assertIn('脚本只核验', passed_report['scopeNotice'])
            self.assertEqual(proc2.stderr, b'')

    def test_tampered_evidence_or_desktop_only_mobile_case_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / 'bundle'
            populate_bundle(root)
            manifest_path = root / 'acceptance_manifest.json'
            manifest = json.loads(manifest_path.read_text(encoding='utf-8'))

            # Tamper evidence file bytes without updating sha256.
            rel = manifest['cases']['T02']['records'][0]['evidenceFiles'][0]['path']
            (root / rel).write_text('tampered content', encoding='utf-8')
            res = device_acceptance.verify_bundle(root)
            self.assertFalse(res['cases']['T02']['acceptedPass'])
            self.assertTrue(any('sha256 mismatch' in p for p in res['cases']['T02']['problems']))

            # Desktop-chrome alone cannot satisfy a real-device requirement like T13.
            t13 = manifest['cases']['T13']
            t13['records'] = [fake_real_record('desktop-chrome')]
            t13['records'][0]['evidenceFiles'] = [{'path': rel, 'sha256': device_acceptance.sha256_file(root / rel)}]
            manifest_path.write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding='utf-8')
            res2 = device_acceptance.verify_bundle(root)
            self.assertFalse(res2['cases']['T13']['acceptedPass'])
            self.assertTrue(any('missing required platforms' in p for p in res2['cases']['T13']['problems']))

            # Mobile record claiming isPhysicalDevice=false is rejected.
            manifest2 = json.loads(manifest_path.read_text(encoding='utf-8'))
            rec = fake_real_record('ios-safari')
            rec['isPhysicalDevice'] = False
            rec['evidenceFiles'] = [{'path': rel, 'sha256': device_acceptance.sha256_file(root / rel)}]
            problems = device_acceptance.verify_record('T13', rec, root)
            self.assertTrue(any('isPhysicalDevice=true' in p for p in problems))

    def test_t13_requires_desktop_and_mobile_and_add_record_cli(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / 'bundle'
            device_acceptance.create_template(root, 'commit-abc123', sample_code='clip-A')
            # Template records carry build and caseVerdict keys so no KeyError / missing build error occurs.
            manifest = json.loads((root / 'acceptance_manifest.json').read_text(encoding='utf-8'))
            for rec in manifest['cases']['T13']['records']:
                problems = device_acceptance.verify_record('T13', rec, root)
                self.assertFalse(any('missing build' in p for p in problems), problems)

            # T13 with mobile only (missing desktop-chrome) fails.
            populate_bundle(root)
            manifest_path = root / 'acceptance_manifest.json'
            manifest = json.loads(manifest_path.read_text(encoding='utf-8'))
            manifest['cases']['T13']['records'] = [
                r for r in manifest['cases']['T13']['records'] if r['platform'] != 'desktop-chrome'
            ]
            manifest_path.write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding='utf-8')
            res = device_acceptance.verify_bundle(root)
            self.assertFalse(res['cases']['T13']['acceptedPass'])
            self.assertTrue(any('desktop-chrome' in p for p in res['cases']['T13']['problems']))

            # add-record CLI attaches a validated record.
            rel = manifest['cases']['T13']['records'][0]['evidenceFiles'][0]['path']
            rec = fake_real_record('desktop-chrome')
            rec['evidenceFiles'] = [{'path': rel, 'sha256': device_acceptance.sha256_file(root / rel)}]
            rec_path = Path(tmp) / 'record.json'
            rec_path.write_text(json.dumps(rec, ensure_ascii=False), encoding='utf-8')
            proc = subprocess.run([
                sys.executable, str(EVALUATION / 'device_acceptance.py'), 'add-record',
                '--bundle-dir', str(root), '--case-id', 't13', '--record', str(rec_path)],
                capture_output=True, text=True, encoding='utf-8')
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertTrue(device_acceptance.verify_bundle(root)['all13CasesAccepted'])

            # A record with syntheticDataUsed=True is rejected by add-record with non-zero exit.
            bad = dict(rec, syntheticDataUsed=True, platform='wechat-webview', isPhysicalDevice=True)
            rec_path.write_text(json.dumps(bad, ensure_ascii=False), encoding='utf-8')
            proc_bad = subprocess.run([
                sys.executable, str(EVALUATION / 'device_acceptance.py'), 'add-record',
                '--bundle-dir', str(root), '--case-id', 'T13', '--record', str(rec_path)],
                capture_output=True, text=True, encoding='utf-8')
            self.assertNotEqual(proc_bad.returncode, 0)


if __name__ == '__main__':
    unittest.main()
