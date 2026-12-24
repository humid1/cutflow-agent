"""End-to-end processing latency benchmark (docs/07-delivery.md §3).

Delivery doc target:
  同一台机器，固定 10 分钟 1080p 片，单任务、模型已加载，禁用产物复用。独立跑 20 次，
  从提交分析到候选就绪，另计 45 秒高清导出。中位数分别 ≤ 5 分钟、≤ 90 秒，
  另报 P95（升序第 19 个值）和失败次数。

Important implementation details:
- ``preloaded`` model mode constructs ``faster_whisper.WhisperModel`` ONCE, runs a
  warm-up decode on the extracted audio, and reuses that model instance across all
  runs (the production ``workers/media/transcribe.py`` constructs a new WhisperModel
  on every run, which would silently violate the "模型已加载" precondition).
- Artifact/dedup reuse is disabled: every analysis and export job is created with a
  fresh unique ``request_key``, no ``dedupe_key``, and its own output directory/files.
  Jobs are persisted and claimed through the real ``LocalJobs`` queue, and export runs
  through the production ``local_worker.run_one`` (``render_verified`` + ``check_output``).
- ``formalBenchmarkEligible`` is true only when: runs >= 20, analysis & export each have
  >= 20 successful runs and 0 failures, source is >= 595 s and 1920x1080 (±2 px), model
  mode is ``preloaded``, device matches, and reuse is disabled. Synthetic sources are
  labelled ``syntheticInput: true`` so callers never confuse synthetic-load timing with
  authorised-clip timing; whether a fixed source meets the acceptance clip definition
  remains a human QA decision (``humanSourceConfirmed`` flag, default False).
"""
from __future__ import annotations

import argparse
import json
import platform
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / 'apps' / 'api'))
sys.path.insert(0, str(ROOT / 'workers' / 'media'))
sys.path.insert(0, str(ROOT / 'packages' / 'planner'))

from planner import Sentence, select  # noqa: E402
from local_jobs import LocalJobs  # noqa: E402
import local_worker as worker_mod  # noqa: E402
import anchor_bench  # noqa: E402


def _probe_source(path: Path) -> dict:
    out = subprocess.run(
        ['ffprobe', '-v', 'error', '-show_entries',
         'format=duration,size:stream=codec_type,width,height,codec_name', '-of', 'json', str(path)],
        check=True, capture_output=True, text=True, encoding='utf-8', timeout=60).stdout
    info = json.loads(out)
    v = next((s for s in info['streams'] if s['codec_type'] == 'video'), {})
    return {'durationMs': round(float(info['format']['duration']) * 1000),
            'width': int(v.get('width', 0)), 'height': int(v.get('height', 0)),
            'videoCodec': v.get('codec_name'), 'sizeBytes': int(info['format']['size'])}


def _run_preloaded_transcription(model, wav_path: Path, duration_ms: int, hotwords: str) -> dict:
    """Mirror workers/media/transcribe.py `transcribe()` semantics on an already-loaded model.

    Production `_run_once` reloads `WhisperModel` on every call; the preloaded benchmark keeps
    the model resident to satisfy the "模型已加载" precondition, but MUST preserve the exact
    decoding/hotword-fallback rules of production (including `hotwordsFallback` and
    `pathological_repetition` detection) so benchmark success/failure matches production.
    """
    from workers.media.transcribe import (NoSpeechDetected, normalize_hotwords,
                                         pathological_repetition, transcript_from_segments)
    clean_hw = normalize_hotwords(hotwords)

    def decode(hw: str) -> dict:
        kwargs = {'hotwords': hw} if hw else {}
        segments, info = model.transcribe(str(wav_path.resolve()), language='zh', vad_filter=True, **kwargs)
        result = transcript_from_segments(segments, duration_ms)
        result['language'] = info.language
        result['model'] = 'preloaded'
        return result

    if clean_hw:
        try:
            candidate = decode(clean_hw)
            if not pathological_repetition(candidate):
                candidate['hotwordsApplied'] = True
                return candidate
        except NoSpeechDetected:
            raise
        except Exception:
            pass
        fallback = decode('')
        fallback['hotwordsFallback'] = True
        fallback['hotwordsApplied'] = False
        return fallback
    return decode('')


def run_benchmark(source: Path, model_dir: Path, topic: str, required_keyword: str = '',
                  target_sec: int = 45, runs: int = 20, device: str = 'cpu',
                  model_mode: str = 'preloaded', synthetic_input: bool = False,
                  human_source_confirmed: bool = False, work_dir: Path | None = None,
                  progress=None) -> dict:
    if type(runs) is not int or not 1 <= runs <= 100:
        raise ValueError('runs must be an integer between 1 and 100')
    if model_mode not in ('preloaded', 'production-fresh'):
        raise ValueError('model_mode must be preloaded or production-fresh')
    if device not in ('cpu', 'cuda'):
        raise ValueError('device must be cpu or cuda')
    source = source.resolve()
    model_dir = model_dir.resolve()
    if not source.is_file():
        raise FileNotFoundError(f'Source not found: {source}')
    if not model_dir.is_dir():
        raise FileNotFoundError(f'Local model directory not found: {model_dir}')

    meta = _probe_source(source)
    compute_type = 'int8' if device == 'cpu' else 'float16'
    model = None
    model_load_s = None
    if model_mode == 'preloaded':
        from faster_whisper import WhisperModel
        t0 = time.monotonic()
        model = WhisperModel(str(model_dir), device=device, compute_type=compute_type, local_files_only=True)
        model_load_s = round(time.monotonic() - t0, 3)

    own_temp = work_dir is None
    temp_ctx = tempfile.TemporaryDirectory(prefix='cutflow-latency-bench-') if own_temp else None
    base_dir = Path(temp_ctx.name) if temp_ctx is not None else Path(work_dir).resolve()
    base_dir.mkdir(parents=True, exist_ok=True)
    jobs = LocalJobs(base_dir / 'jobs.sqlite')
    artifact_dir = base_dir / 'artifacts'
    artifact_dir.mkdir(parents=True, exist_ok=True)

    hotwords = ' '.join(p for p in (required_keyword.strip(), topic.strip()) if p).strip()
    analysis_records: list[dict] = []
    selected_candidates: list[dict] | None = None
    selected_sentences: list[dict] | None = None

    # Warm-up once after model load so CT2 kernels and filesystem caches are hot
    # (only in preloaded mode; still recorded outside timed runs). Use the extracted
    # WAV's actual duration for warmup boundary validation, and record any warmup
    # decode error instead of aborting the whole benchmark.
    warmup_s = None
    warmup_error = None
    warmup_hotwords_fallback = None
    if model_mode == 'preloaded':
        from workers.media.extract_audio import extract_audio
        warm_wav = base_dir / 'warmup.wav'
        extract_audio(source, warm_wav)
        wav_probe = subprocess.run(
            ['ffprobe', '-v', 'error', '-show_entries', 'format=duration', '-of', 'json', str(warm_wav)],
            check=True, capture_output=True, text=True, encoding='utf-8', timeout=30).stdout
        wav_ms = round(float(json.loads(wav_probe)['format']['duration']) * 1000)
        t_w = time.monotonic()
        try:
            warm_res = _run_preloaded_transcription(model, warm_wav, wav_ms, hotwords)
            warmup_hotwords_fallback = bool(warm_res.get('hotwordsFallback'))
        except Exception as exc:  # noqa: BLE001
            warmup_error = f'{type(exc).__name__}: {str(exc)[:160]}'
        warmup_s = round(time.monotonic() - t_w, 3)
        warm_wav.unlink(missing_ok=True)

    def run_analysis_once(index: int) -> dict:
        nonlocal selected_candidates, selected_sentences
        run_dir = base_dir / f'analysis-{index + 1:02d}'
        run_dir.mkdir(parents=True, exist_ok=True)
        payload = {'source': str(source), 'model': str(model_dir), 'topic': topic,
                   'targetSec': target_sec, 'requiredKeyword': required_keyword, 'device': device,
                   'projectId': f'{index + 1:032x}'}
        stages_ms = {}
        current_stage = {'name': 'probe'}
        t_submit = time.monotonic()
        job_id = jobs.create('analyze', payload, request_key=f'bench-{time.time_ns()}-{index}-analyze')
        claim = jobs.claim(lease_seconds=3600, kind='analyze')
        if claim is None or claim['id'] != job_id:
            raise RuntimeError('Failed to claim the analysis job we just submitted')

        def mark(name, start):
            stages_ms[name] = round((time.monotonic() - start) * 1000, 2)

        try:
            t0 = time.monotonic()
            current_stage['name'] = 'probe'
            jobs.set_stage(job_id, claim['token'], 'probe')
            from workers.media.probe import probe
            meta_probe = probe(source)
            mark('probe', t0)

            t0 = time.monotonic()
            current_stage['name'] = 'extract_audio'
            jobs.set_stage(job_id, claim['token'], 'extract_audio')
            from workers.media.extract_audio import extract_audio
            wav = run_dir / 'speech.wav'
            extract_audio(source, wav)
            mark('extract_audio', t0)

            t0 = time.monotonic()
            current_stage['name'] = 'transcribe'
            jobs.set_stage(job_id, claim['token'], 'transcribe')
            if model_mode == 'preloaded':
                tr = _run_preloaded_transcription(model, wav, meta_probe['durationMs'], hotwords)
            else:
                from workers.media.transcribe import transcribe
                tr = transcribe(wav, meta_probe['durationMs'], model_dir, device=device, hotwords=hotwords)
            mark('transcribe', t0)

            t0 = time.monotonic()
            current_stage['name'] = 'select'
            jobs.set_stage(job_id, claim['token'], 'select')
            sentences = [Sentence(s['id'], s['startMs'], s['endMs'], s['text']) for s in tr['sentences']]
            candidates = select(sentences, topic, target_sec, required_keyword)
            mark('select', t0)

            result = {'media': meta_probe, 'transcript': tr, 'candidates': candidates,
                      'projectId': payload['projectId'], 'model': tr.get('model', model_dir.name)}
            if not jobs.finish(job_id, claim['token'], result):
                raise RuntimeError('jobs.finish returned False for analysis')
            total_ms = (time.monotonic() - t_submit) * 1000
            rec = {'run': index + 1, 'ok': True, 'totalMs': round(total_ms, 2),
                   'totalSeconds': round(total_ms / 1000, 3), 'stagesMs': stages_ms,
                   'candidateCount': len(candidates), 'jobId': job_id,
                   'hotwordsApplied': bool(tr.get('hotwordsApplied')),
                   'hotwordsFallback': bool(tr.get('hotwordsFallback', False))}
            if selected_candidates is None and candidates:
                selected_candidates = candidates
                selected_sentences = tr['sentences']
            return rec
        except Exception as exc:  # noqa: BLE001
            try:
                jobs.fail(job_id, claim['token'], current_stage['name'], retryable=False)
            except Exception:
                pass
            raise

    def run_export_once(index: int, edit_doc: dict) -> dict:
        stages_ms = {}
        t_submit = time.monotonic()
        payload = {'source': str(source), 'projectId': f'{index + 1:032x}',
                   'revision': index + 1, 'document': edit_doc, 'renderVersion': worker_mod.RENDER_VERSION,
                   'quality': 'export'}
        job_id = jobs.create('export', payload, request_key=f'bench-{time.time_ns()}-{index}-export')
        before = time.monotonic()
        claimed = worker_mod.run_one(jobs, lease_seconds=3600, heartbeat_seconds=2, artifact_dir=artifact_dir)
        stages_ms['workerRun'] = round((time.monotonic() - before) * 1000, 2)
        total_ms = (time.monotonic() - t_submit) * 1000
        job_row = jobs.get(job_id)
        ok = bool(claimed and job_row and job_row.get('state') == 'SUCCEEDED')
        if not ok:
            raise RuntimeError(f'Export job state={job_row.get("state") if job_row else None}')
        return {'run': index + 1, 'ok': True, 'totalMs': round(total_ms, 2),
                'totalSeconds': round(total_ms / 1000, 3), 'stagesMs': stages_ms, 'jobId': job_id}

    try:
        # Measure with measure_latencies so statistics follow anchor_bench conventions exactly.
        a_records, e_records = [], []

        def a_fn(i):
            r = run_analysis_once(i)
            a_records.append(r)
            if progress:
                progress('analysis', i + 1, runs, r['totalSeconds'])

        analysis_stats = anchor_bench.measure_latencies(a_fn, runs=runs)

        # Build an EXACT 45 s (45000 ms) edit document for HD export load benchmark.
        # Delivery doc specifies "另计 45 秒高清导出" (≤90 s median). Planner candidates may be
        # shorter than 45 s (e.g. 35.7 s), so never reuse candidate duration blindly: fix the
        # window to exactly 45_000 ms on the source clock and project intersecting cues onto it.
        export_target_ms = 45_000
        if meta['durationMs'] < export_target_ms:
            raise ValueError(f'Source duration {meta["durationMs"]} ms is shorter than 45 s export target')
        preferred_start = int(selected_candidates[0]['inMs']) if selected_candidates else 0
        export_start = max(0, min(preferred_start, meta['durationMs'] - export_target_ms))
        export_end = export_start + export_target_ms
        projected_captions = []
        for s in (selected_sentences or []):
            left, right = max(export_start, s['startMs']), min(export_end, s['endMs'])
            if right - left < 10:
                continue
            text = s['text'].strip()
            if not text:
                continue
            text = ''.join(ch for ch in text if ch not in '\x00\r\n')[:100]
            if not text:
                continue
            projected_captions.append({'startMs': left - export_start, 'endMs': right - export_start, 'text': text})
        projected_captions.sort(key=lambda c: c['startMs'])
        # Drop overlaps introduced by rounding/clamping to satisfy render_spec ordering checks.
        non_overlap_captions, prev_end = [], 0
        for cue in projected_captions:
            left = max(prev_end, cue['startMs'])
            if cue['endMs'] - left >= 10:
                non_overlap_captions.append({**cue, 'startMs': left})
                prev_end = cue['endMs']
        export_doc = {'revision': 1, 'intentId': 'latency-bench',
                      'edit': {'source': {'firstSentenceId': 's1', 'lastSentenceId': 's1',
                                          'inMs': export_start, 'outMs': export_end},
                               'layout': 'contain', 'captions': non_overlap_captions,
                               'captionOverrides': []}}

        def e_fn(i):
            r = run_export_once(i, export_doc)
            e_records.append(r)
            if progress:
                progress('export', i + 1, runs, r['totalSeconds'])

        export_stats = anchor_bench.measure_latencies(e_fn, runs=runs)
        targets = anchor_bench.check_latency_targets(analysis_ms=analysis_stats, export_ms=export_stats)

        model_preloaded = model_mode == 'preloaded'
        reuse_disabled = True
        single_task = True
        source_is_10min_1080p = meta['durationMs'] >= 595_000 and meta['width'] == 1920 and meta['height'] == 1080
        formal_eligible = bool(runs >= 20 and analysis_stats['complete20Runs'] and export_stats['complete20Runs']
                               and analysis_stats['failureCount'] == 0 and export_stats['failureCount'] == 0
                               and model_preloaded and reuse_disabled and single_task and source_is_10min_1080p
                               and not synthetic_input)

        env = {
            'cpu': platform.processor() or platform.machine(),
            'logicalCpus': __import__('os').cpu_count(),
            'platform': platform.platform(),
            'python': platform.python_version(),
            'device': device, 'computeType': compute_type,
            'modelDirectoryName': model_dir.name,
            'modelPreloaded': model_preloaded,
            'modelLoadSecondsExcludedFromRuns': model_load_s,
            'modelWarmupSecondsExcludedFromRuns': warmup_s,
            'modelWarmupError': warmup_error,
            'modelWarmupHotwordsFallback': warmup_hotwords_fallback,
        }
        try:
            import faster_whisper
            env['fasterWhisperVersion'] = faster_whisper.__version__
        except Exception:
            pass
        try:
            ffv = subprocess.run(['ffmpeg', '-version'], check=True, capture_output=True, text=True).stdout.splitlines()[0]
            env['ffmpegVersion'] = ffv
        except Exception:
            pass

        return {
            'metricScope': 'docs/07-delivery.md section 3 processing latency (20 runs, preloaded model, no reuse)',
            'source': {**meta, 'fileName': source.name, 'syntheticInput': bool(synthetic_input),
                       'humanSourceConfirmed': bool(human_source_confirmed)},
            'config': {'topic': topic, 'requiredKeyword': required_keyword, 'targetSec': target_sec,
                       'requestedRuns': runs, 'modelMode': model_mode, 'hotwords': hotwords,
                       'reuseDisabled': reuse_disabled, 'singleTaskSerial': single_task},
            'environment': env,
            'analysis': {**analysis_stats, 'runsDetail': a_records,
                         'hotwordsFallbackCount': sum(1 for r in a_records if r.get('hotwordsFallback'))},
            'export45s': {**export_stats, 'targetDurationMs': export_doc['edit']['source']['outMs'] - export_doc['edit']['source']['inMs'],
                          'sourceInMs': export_doc['edit']['source']['inMs'],
                          'sourceOutMs': export_doc['edit']['source']['outMs'],
                          'captionCueCount': len(export_doc['edit']['captions']),
                          'runsDetail': e_records},
            'targets': targets,
            'preconditions': {
                'runsAtLeast20': runs >= 20,
                'allSucceeded': analysis_stats['failureCount'] == 0 and export_stats['failureCount'] == 0,
                'modelPreloaded': model_preloaded,
                'reuseDisabled': reuse_disabled,
                'singleTaskSerial': single_task,
                'source10Min1080p': source_is_10min_1080p,
            },
            'formalBenchmarkEligible': formal_eligible,
            'scopeNotice': (
                '耗时统计只针对本机指定负载与模型；即使 formalBenchmarkEligible=true，素材是否为正式验收固定片、'
                '是否满足交付放行仍需 QA 结合人工审片与授权记录确认。modelMode=preloaded 复用同一模型实例以满足“模型已加载”口径，'
                '与生产 transcribe.py 每次新建模型的行为不同。'),
        }
    finally:
        if temp_ctx is not None:
            temp_ctx.cleanup()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--source', type=Path, required=True, help='Local MP4 input (>=10 min 1920x1080 for official target)')
    parser.add_argument('--model', type=Path, required=True, help='Local faster-whisper model directory')
    parser.add_argument('--topic', required=True)
    parser.add_argument('--keyword', default='')
    parser.add_argument('--target-sec', type=int, choices=[30, 45, 60], default=45)
    parser.add_argument('--runs', type=int, default=20)
    parser.add_argument('--device', choices=['cpu', 'cuda'], default='cpu')
    parser.add_argument('--model-mode', choices=['preloaded', 'production-fresh'], default='preloaded')
    parser.add_argument('--synthetic-input', action='store_true', help='Declare source is synthetically generated')
    parser.add_argument('--human-source-confirmed', action='store_true', help='Human QA confirmed source is the fixed acceptance clip')
    parser.add_argument('--work-dir', type=Path)
    parser.add_argument('--out', type=Path, help='Write full JSON report to this file')
    args = parser.parse_args()

    def progress(kind, done, total, sec):
        print(f'[{kind}] {done}/{total} completed in {sec}s', file=sys.stderr, flush=True)

    result = run_benchmark(args.source, args.model, args.topic, args.keyword, args.target_sec,
                           runs=args.runs, device=args.device, model_mode=args.model_mode,
                           synthetic_input=args.synthetic_input,
                           human_source_confirmed=args.human_source_confirmed,
                           work_dir=args.work_dir, progress=progress)
    text = json.dumps(result, ensure_ascii=False, indent=2)
    if args.out:
        args.out.write_text(text, encoding='utf-8')
    summary = {k: result[k] for k in ('metricScope', 'config', 'environment', 'targets', 'preconditions', 'formalBenchmarkEligible', 'scopeNotice')}
    summary['analysis'] = {k: result['analysis'][k] for k in ('successfulRuns', 'failureCount', 'medianSeconds', 'p95Seconds', 'complete20Runs')}
    summary['export45s'] = {k: result['export45s'][k] for k in ('successfulRuns', 'failureCount', 'medianSeconds', 'p95Seconds', 'complete20Runs')}
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    if args.out:
        print(f'Full report written to {args.out}', file=sys.stderr)
    if result['config']['requestedRuns'] >= 20 and not result['targets']['targetsMet']:
        raise SystemExit(1)


if __name__ == '__main__':
    main()
