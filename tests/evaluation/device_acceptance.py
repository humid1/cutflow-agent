"""T01–T13 real-device acceptance evidence bundle builder and strict verifier.

Generates a standard evidence manifest following docs/07-delivery.md sections 2-3 and
verifies submitted records:
- Every case must record a real device model, OS + version, browser + version, build,
  network condition, expected result, observed result, tester, retest reviewer and date.
- Every evidence file must exist inside the evidence bundle, be non-empty and match
  its recorded SHA-256.
- Cases T01, T02, T05, T07, T08, T11, T12 require records on both ios-safari and
  android-chrome; T13 additionally requires desktop-chrome ("桌面上传、手机登录审片").
- 'not-run', missing files, synthetic placeholders or self-reported 'pass' without
  artifacts never produce an accepted result.

This script only validates evidence completeness and consistency; a human QA lead
still owns whether the observed behaviour satisfies each test case's semantics.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import re
import sys
from datetime import date
from pathlib import Path

CASE_IDS = [f'T{i:02d}' for i in range(1, 14)]
REQUIRED_PLATFORMS = {
    'T01': ('ios-safari', 'android-chrome'),
    'T02': ('ios-safari', 'android-chrome'),
    'T05': ('ios-safari', 'android-chrome'),
    'T07': ('ios-safari', 'android-chrome'),
    'T08': ('ios-safari', 'android-chrome'),
    'T11': ('ios-safari', 'android-chrome'),
    'T12': ('ios-safari', 'android-chrome'),
    'T13': ('desktop-chrome', 'ios-safari', 'android-chrome'),
}
MOBILE_PLATFORMS = {'ios-safari', 'android-chrome', 'wechat-webview'}
ALLOWED_PLATFORMS = MOBILE_PLATFORMS | {'desktop-chrome'}
VERDICTS = {'PASS', 'FAIL', 'BLOCKED', 'NOT_RUN'}
DATE_RE = re.compile(r'^\d{4}-\d{2}-\d{2}$')


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open('rb') as f:
        while chunk := f.read(1024 * 1024):
            h.update(chunk)
    return h.hexdigest()


def create_template(bundle_dir: Path, build: str, sample_code: str = '') -> Path:
    bundle_dir = bundle_dir.resolve()
    (bundle_dir / 'evidence').mkdir(parents=True, exist_ok=True)
    cases = {}
    for cid in CASE_IDS:
        cases[cid] = {
            'caseId': cid, 'verdict': 'NOT_RUN', 'sampleCode': sample_code, 'build': build,
            'requiredPlatforms': list(REQUIRED_PLATFORMS.get(cid, ('desktop-chrome',))),
            'records': [
                {
                    'platform': platform, 'deviceModel': '', 'osVersion': '', 'browserVersion': '',
                    'isPhysicalDevice': platform in MOBILE_PLATFORMS,
                    'network': '', 'build': build, 'configSummary': '', 'expected': '', 'observed': '',
                    'evidenceFiles': [], 'conclusion': '', 'tester': '', 'retestReviewer': '',
                    'date': '', 'syntheticDataUsed': None, 'caseVerdict': 'NOT_RUN',
                }
                for platform in REQUIRED_PLATFORMS.get(cid, ('desktop-chrome',))
            ],
        }
    manifest = {'formatVersion': 1, 'bundleCreatedForBuild': build, 'cases': cases}
    path = bundle_dir / 'acceptance_manifest.json'
    path.write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding='utf-8')
    return path


def verify_record(cid: str, record: dict, bundle_dir: Path) -> list[str]:
    problems = []
    platform = record.get('platform')
    if platform not in ALLOWED_PLATFORMS:
        problems.append(f'unsupported platform {platform!r}')
    if platform in MOBILE_PLATFORMS and record.get('isPhysicalDevice') is not True:
        problems.append('mobile platform record must confirm isPhysicalDevice=true')
    for field in ('deviceModel', 'osVersion', 'browserVersion', 'build', 'network',
                  'configSummary', 'expected', 'observed', 'conclusion', 'tester', 'retestReviewer'):
        value = record.get(field)
        if not isinstance(value, str) or not value.strip():
            problems.append(f'missing {field}')
    test_date = record.get('date')
    if not isinstance(test_date, str) or not DATE_RE.fullmatch(test_date):
        problems.append('date must be YYYY-MM-DD')
    else:
        try:
            date.fromisoformat(test_date)
        except ValueError:
            problems.append('date is not a valid calendar date')
    # Explicitly reject obvious placeholder strings rather than trusting non-empty strings.
    for field in ('expected', 'observed', 'conclusion', 'deviceModel'):
        value = record.get(field, '')
        if isinstance(value, str) and value.strip().upper() in ('TBD', 'TODO', 'N/A', 'PENDING', '待补', '待定'):
            problems.append(f'{field} contains a placeholder value')
    if record.get('syntheticDataUsed') is not False:
        problems.append('syntheticDataUsed must explicitly be false for acceptance evidence')
    files = record.get('evidenceFiles')
    if not isinstance(files, list) or not files:
        problems.append('at least one evidence file with SHA-256 is required')
    else:
        root = bundle_dir.resolve()
        for entry in files:
            if not isinstance(entry, dict) or not isinstance(entry.get('path'), str):
                problems.append('each evidence file needs {path, sha256}')
                continue
            rel = Path(entry['path'])
            if rel.is_absolute() or '..' in rel.parts:
                problems.append(f'evidence path escapes bundle: {entry["path"]}')
                continue
            target = (root / rel).resolve()
            if root not in target.parents or not target.is_file():
                problems.append(f'evidence file missing: {entry["path"]}')
                continue
            if target.stat().st_size == 0:
                problems.append(f'evidence file is empty: {entry["path"]}')
                continue
            digest = sha256_file(target)
            if entry.get('sha256') != digest:
                problems.append(f'sha256 mismatch: {entry["path"]}')
    return problems


def verify_bundle(bundle_dir: Path) -> dict:
    bundle_dir = bundle_dir.resolve()
    manifest_path = bundle_dir / 'acceptance_manifest.json'
    if not manifest_path.is_file():
        raise ValueError(f'acceptance_manifest.json not found in {bundle_dir}')
    manifest = json.loads(manifest_path.read_text(encoding='utf-8-sig'))
    cases = manifest.get('cases') if isinstance(manifest, dict) else None
    if not isinstance(cases, dict):
        raise ValueError('manifest needs a cases object')
    missing_cases = [cid for cid in CASE_IDS if cid not in cases]
    extra_cases = [cid for cid in cases if cid not in CASE_IDS]

    results = {}
    all_pass = not missing_cases and not extra_cases
    for cid in CASE_IDS:
        entry = cases.get(cid)
        if not isinstance(entry, dict):
            all_pass = False
            continue
        problems = []
        verdict = entry.get('verdict')
        if verdict not in VERDICTS:
            problems.append(f'invalid verdict {verdict!r}')
        if verdict != 'PASS':
            problems.append(f'verdict is {verdict}, not PASS')
        if not isinstance(entry.get('sampleCode'), str) or not entry.get('sampleCode', '').strip():
            problems.append('sampleCode must identify the test asset used')
        records = entry.get('records')
        required_platforms = REQUIRED_PLATFORMS.get(cid, ('desktop-chrome',))
        seen_platforms = set()
        if not isinstance(records, list) or not records:
            problems.append('records must be a non-empty list')
            records = []
        for index, record in enumerate(records):
            if not isinstance(record, dict):
                problems.append(f'record {index} is not an object')
                continue
            record_problems = verify_record(cid, record, bundle_dir)
            for item in record_problems:
                problems.append(f'record[{index}]({record.get("platform")}): {item}')
            if record.get('platform') in ALLOWED_PLATFORMS:
                seen_platforms.add(record['platform'])
        missing_platforms = [p for p in required_platforms if p not in seen_platforms]
        if missing_platforms:
            problems.append(f'missing required platforms: {missing_platforms}')
        results[cid] = {'acceptedPass': not problems, 'verdict': verdict, 'problems': problems}
        if problems:
            all_pass = False

    return {
        'all13CasesAccepted': all_pass,
        'missingCases': missing_cases, 'unexpectedCases': extra_cases,
        'acceptedCount': sum(1 for r in results.values() if r['acceptedPass']),
        'totalRequired': len(CASE_IDS),
        'cases': results,
        'scopeNotice': ('脚本只核验记录完整性、平台覆盖、证据文件存在性与 SHA-256；'
                        '单条记录的业务结论仍需由人工按 docs/07-delivery.md 第 2 节判定。'),
    }


def add_record_to_case(bundle_dir: Path, case_id: str, record_file: Path) -> Path:
    if case_id not in CASE_IDS:
        raise ValueError(f'Unknown case id: {case_id}')
    record = json.loads(record_file.read_text(encoding='utf-8-sig'))
    problems = verify_record(case_id, record, bundle_dir.resolve())
    if problems:
        raise ValueError('Record failed validation: ' + '; '.join(problems))
    if record.get('caseVerdict') not in VERDICTS:
        raise ValueError('record.caseVerdict must be one of PASS, FAIL, BLOCKED, NOT_RUN')
    manifest_path = bundle_dir.resolve() / 'acceptance_manifest.json'
    manifest = json.loads(manifest_path.read_text(encoding='utf-8-sig'))
    manifest['cases'][case_id]['records'] = [
        r for r in manifest['cases'][case_id]['records']
        if r.get('platform') != record['platform']
    ] + [record]
    manifest['cases'][case_id]['verdict'] = record['caseVerdict']
    manifest_path.write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding='utf-8')
    return manifest_path


def main() -> None:
    # JSON and diagnostics sent to a pipe or redirected file have a stable UTF-8
    # contract even when Windows uses a legacy system code page. Keep the
    # terminal's configured encoding when writing directly to an interactive TTY.
    for stream in (sys.stdout, sys.stderr):
        if not stream.isatty() and hasattr(stream, 'reconfigure'):
            stream.reconfigure(encoding='utf-8', errors='strict')
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest='command', required=True)

    init = sub.add_parser('init', help='Create an empty T01–T13 acceptance evidence template')
    init.add_argument('--bundle-dir', type=Path, required=True)
    init.add_argument('--build', required=True)
    init.add_argument('--sample-code', default='')

    add = sub.add_parser('add-record', help='Validate one record JSON and attach it to its case')
    add.add_argument('--bundle-dir', type=Path, required=True)
    add.add_argument('--case-id', required=True, help='T01..T13')
    add.add_argument('--record', type=Path, required=True)

    check = sub.add_parser('verify', help='Verify a completed acceptance evidence bundle')
    check.add_argument('--bundle-dir', type=Path, required=True)

    args = parser.parse_args()
    if args.command == 'init':
        path = create_template(args.bundle_dir, args.build, args.sample_code)
        print(json.dumps({'ok': True, 'manifest': str(path)}, ensure_ascii=False))
    elif args.command == 'add-record':
        try:
            path = add_record_to_case(args.bundle_dir, args.case_id.upper(), args.record)
        except (OSError, ValueError) as exc:
            raise SystemExit(str(exc)) from exc
        print(json.dumps({'ok': True, 'manifest': str(path)}, ensure_ascii=False))
    else:
        result = verify_bundle(args.bundle_dir)
        print(json.dumps(result, ensure_ascii=False, indent=2))
        if not result['all13CasesAccepted']:
            raise SystemExit(1)


if __name__ == '__main__':
    main()
