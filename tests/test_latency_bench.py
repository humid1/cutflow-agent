import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
EVALUATION = ROOT / 'tests' / 'evaluation'
sys.path.insert(0, str(EVALUATION))
sys.path.insert(0, str(ROOT / 'workers' / 'media'))
import latency_bench  # noqa: E402


class _FakeSeg:
    def __init__(self, start, end, text):
        self.start, self.end, self.text = start, end, text


class _FakeInfo:
    language = 'zh'


class LatencyHotwordFallbackTest(unittest.TestCase):
    def test_preloaded_transcription_mirrors_production_fallback_rules(self):
        class StubModel:
            def __init__(self, behaviors):
                self.behaviors = list(behaviors)
                self.calls = []

            def transcribe(self, path, **kwargs):
                self.calls.append(kwargs)
                item = self.behaviors.pop(0)
                if isinstance(item, Exception):
                    raise item
                return iter(item), _FakeInfo()

        # 1) Hotword decode raises timestamp-out-of-range ValueError -> fallback without hotwords.
        m = StubModel([
            [_FakeSeg(0, 4.0, '好')],
            [_FakeSeg(0, 1.0, '第一句'), _FakeSeg(1.0, 2.5, '第二句')],
        ])
        # First call yields a segment whose end overruns duration_ms (5000 ms) by 4000 ms (>500).
        m.behaviors[0] = [_FakeSeg(0, 9.0, '越界句')]
        r = latency_bench._run_preloaded_transcription(m, Path('dummy.wav'), 5000, '公路')
        self.assertEqual(len(m.calls), 2)
        self.assertEqual(m.calls[0].get('hotwords'), '公路')
        self.assertNotIn('hotwords', m.calls[1])
        self.assertTrue(r['hotwordsFallback'])
        self.assertFalse(r['hotwordsApplied'])
        self.assertEqual(len(r['sentences']), 2)

        # 2) Pathological repetition passes timestamp checks -> still falls back.
        m2 = StubModel([
            [_FakeSeg(0, 2.0, '公路' * 12)],
            [_FakeSeg(0, 2.0, '正常句子内容')],
        ])
        r2 = latency_bench._run_preloaded_transcription(m2, Path('dummy.wav'), 5000, '公路')
        self.assertEqual(len(m2.calls), 2)
        self.assertTrue(r2['hotwordsFallback'])
        self.assertFalse(r2['hotwordsApplied'])

        # 3) NoSpeechDetected must NOT trigger fallback (production transcribe.py re-raises it).
        from workers.media.transcribe import NoSpeechDetected
        m3 = StubModel([
            [_FakeSeg(0, 1.0, '   ')],  # blank text -> NoSpeechDetected
            [_FakeSeg(0, 1.0, '不应被调用')],
        ])
        with self.assertRaises(NoSpeechDetected):
            latency_bench._run_preloaded_transcription(m3, Path('dummy.wav'), 5000, '公路')
        self.assertEqual(len(m3.calls), 1)

        # 4) Clean hotword decode uses hotwordsApplied=True and only one decode pass.
        m4 = StubModel([[_FakeSeg(0, 2.0, '公路桥知识讲解')]])
        r4 = latency_bench._run_preloaded_transcription(m4, Path('dummy.wav'), 5000, '公路')
        self.assertEqual(len(m4.calls), 1)
        self.assertTrue(r4['hotwordsApplied'])
        self.assertNotIn('hotwordsFallback', r4)


class LatencyBenchTest(unittest.TestCase):
    def test_real_preloaded_model_and_exports_without_reuse(self):
        model_dir = ROOT / 'output' / 'whisper-tiny'
        if not model_dir.is_dir() or not (model_dir / 'model.bin').is_file():
            self.skipTest('Local output/whisper-tiny model is not present')
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            # Build a 24 s source with continuous Chinese-like speech (or tone-modulated speech fallback).
            # Use real Mandarin TTS via SAPI if available so VAD has real speech to decode.
            wav = folder / 'speech.wav'
            ps_script = folder / 'tts.ps1'
            # Non-repeating sentences avoid Whisper's compression-ratio temperature fallback
            # on verbatim loops (which is nondeterministic by design). Each sentence starts a
            # fresh VAD segment.
            sentences_tts = [
                '今天我们来讲解阴天窗边人像布光的基本方法。',
                '首先要保持环境光柔和并且注意人物面部的侧光方向。',
                '窗户的位置决定了主光从哪里来以及阴影落在哪一边。',
                '如果房间里的反差太大可以先用一块反光板补亮暗部。',
                '拍摄之前请检查相机白平衡是否固定在了合适的色温。',
                '三脚架的高度应该与人物的眼睛保持大致平齐的位置。',
                '背景尽量选择深色或者中性色的墙面避免分散注意力。',
                '录制过程中不要让电风扇或者空调出风口对着麦克风吹。',
                '最后我们回放一遍刚才录制的片段确认声音清楚没有爆音。',
                '以上就是今天关于室内人像布光要分享的全部内容了。',
            ]
            ps_script.write_text(
                "param([string]$OutWav)\n"
                "Add-Type -AssemblyName System.Speech\n"
                "$s = New-Object System.Speech.Synthesis.SpeechSynthesizer\n"
                "$s.SelectVoice('Microsoft Huihui Desktop')\n"
                "$s.SetOutputToWaveFile($OutWav)\n"
                "$texts = @(\n" + ",\n".join(f"  '{t}'" for t in sentences_tts) + "\n)\n"
                "foreach ($t in $texts) { $s.Speak($t); $s.Speak([System.Speech.Synthesis.PromptBuilder]::new()) }\n"
                "$s.Dispose()\n", encoding='utf-8')
            try:
                subprocess.run(['pwsh', '-NoProfile', '-File', str(ps_script), str(wav)],
                               check=True, capture_output=True, timeout=120)
            except Exception as exc:
                self.skipTest(f'pwsh + Microsoft Huihui Desktop TTS unavailable: {exc}')
            if not wav.is_file() or wav.stat().st_size == 0:
                self.skipTest('SAPI TTS produced an empty wav file')
            # Append tail padding so last utterance ends well before EOF (no boundary overrun).
            src = folder / 'src.mp4'
            subprocess.run([
                'ffmpeg', '-hide_banner', '-loglevel', 'error', '-y',
                '-i', str(wav), '-f', 'lavfi', '-i', 'color=c=gray:s=640x360:r=30:d=120',
                '-filter_complex', '[0:a]apad,atrim=duration=80[a]',
                '-map', '1:v', '-map', '[a]', '-c:v', 'libx264', '-preset', 'ultrafast',
                '-c:a', 'aac', '-ar', '48000', '-t', '80', str(src)], check=True, timeout=120)

            loaded_calls = []
            import faster_whisper
            real_cls = faster_whisper.WhisperModel

            class TrackingModel:
                def __init__(self, *args, **kwargs):
                    loaded_calls.append((args, kwargs))
                    self._inner = real_cls(*args, **kwargs)

                def transcribe(self, *args, **kwargs):
                    return self._inner.transcribe(*args, **kwargs)

            faster_whisper.WhisperModel = TrackingModel
            try:
                result = latency_bench.run_benchmark(
                    src, model_dir, topic='布光', required_keyword='', target_sec=45, runs=2,
                    device='cpu', model_mode='preloaded', synthetic_input=True)
            finally:
                faster_whisper.WhisperModel = real_cls

            # Model constructed exactly once (preloaded + reused across 2 runs + warmup), zero per-run reloads.
            self.assertEqual(len(loaded_calls), 1, loaded_calls)
            self.assertTrue(result['analysis']['complete20Runs'] is False)
            self.assertEqual(result['analysis']['successfulRuns'], 2, result['analysis']['failures'])
            self.assertEqual(result['export45s']['successfulRuns'], 2, result['export45s']['failures'])
            self.assertEqual(result['analysis']['failureCount'], 0)
            self.assertEqual(result['export45s']['failureCount'], 0)
            self.assertEqual(result['export45s']['targetDurationMs'], 45000)
            self.assertTrue(result['config']['reuseDisabled'])
            # Unique job IDs across runs prove artifact/dedup reuse was disabled.
            a_ids = {r['jobId'] for r in result['analysis']['runsDetail']}
            e_ids = {r['jobId'] for r in result['export45s']['runsDetail']}
            self.assertEqual(len(a_ids), 2)
            self.assertEqual(len(e_ids), 2)
            self.assertFalse(a_ids & e_ids)
            # 2 runs cannot satisfy official 20-run eligibility even if every precondition except runs were met.
            self.assertFalse(result['preconditions']['runsAtLeast20'])
            self.assertFalse(result['formalBenchmarkEligible'])
            self.assertFalse(result['targets']['targetsMet'])

            # production-fresh mode constructs WhisperModel per transcription (documents difference vs preloaded).
            # Use runs=1 and only analysis path by keeping export tiny: runs=1 still does 1 export, acceptable on 95s clip.
            fresh_calls = []
            def counting_init(self, *args, **kwargs):
                fresh_calls.append(1)
                orig_init(self, *args, **kwargs)

            orig_init = real_cls.__init__
            real_cls.__init__ = counting_init
            try:
                r2 = latency_bench.run_benchmark(
                    src, model_dir, topic='布光', target_sec=45, runs=1, device='cpu',
                    model_mode='production-fresh', synthetic_input=True)
            finally:
                real_cls.__init__ = orig_init
            self.assertEqual(len(fresh_calls), 1)
            self.assertFalse(r2['environment']['modelPreloaded'])
            self.assertFalse(r2['preconditions']['modelPreloaded'])


if __name__ == '__main__':
    unittest.main()
