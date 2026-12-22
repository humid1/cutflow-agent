import importlib.util
import itertools
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

spec = importlib.util.spec_from_file_location('word_timing_reference',
    Path(__file__).resolve().parent / 'evaluation' / 'word_timing_reference.py')
evaluation = importlib.util.module_from_spec(spec)
spec.loader.exec_module(evaluation)


class WordTimingReferenceTest(unittest.TestCase):
    def setUp(self):
        self.reference = [{'word': '甲', 'start': .1, 'end': .3},
                          {'word': '乙', 'start': .3, 'end': .6}]

    def test_exact_text_compares_token_span_to_first_and_last_reference(self):
        word = SimpleNamespace(word='甲乙。', start=.15, end=.7)
        segment = SimpleNamespace(start=0, end=1, text='甲乙。', words=[word])
        result = evaluation.compare(self.reference, [segment], 1)
        self.assertTrue(result['exact_normalized_text'])
        self.assertEqual(result['compared_tokens'], 1)
        self.assertEqual(result['mean_start_error_ms'], 50.0)
        self.assertEqual(result['mean_end_error_ms'], 100.0)
        self.assertNotIn('甲', str(result))

    def test_mismatch_and_missing_word_alignment_are_not_compared(self):
        for segment in (SimpleNamespace(start=0, end=1, text='甲丙', words=[SimpleNamespace(word='甲丙', start=0, end=1)]),
                        SimpleNamespace(start=0, end=1, text='甲乙', words=None),
                        SimpleNamespace(start=0, end=1, text='甲丙', words=[SimpleNamespace(word='甲乙', start=0, end=1)])):
            with self.subTest(segment=segment):
                result = evaluation.compare(self.reference, [segment], 1)
                self.assertFalse(result['exact_normalized_text'])
                self.assertEqual(result['compared_tokens'], 0)
                self.assertIsNone(result['invalid_tokens'])
                self.assertIsNone(result['mean_start_error_ms'])

    def test_bad_hypothesis_time_is_counted_and_bad_reference_is_rejected(self):
        segment = SimpleNamespace(start=0, end=1, text='甲乙', words=[
            SimpleNamespace(word='甲', start=.1, end=.1), SimpleNamespace(word='乙', start=.3, end=.6)])
        result = evaluation.compare(self.reference, [segment], 1)
        self.assertEqual(result['invalid_tokens'], 1)
        self.assertEqual(result['compared_tokens'], 1)
        self.reference[1]['start'] = .2
        with self.assertRaises(ValueError):
            evaluation.compare(self.reference, [segment], 1)

    def test_unique_matching_skips_insertions_and_ambiguous_repetition(self):
        self.assertEqual(evaluation.unique_lcs_pairs('甲乙丙', '甲错乙丙'), {0: 0, 2: 1, 3: 2})
        self.assertEqual(evaluation.unique_lcs_pairs('甲', '甲甲'), {})
        self.assertEqual(evaluation.unique_lcs_pairs('甲甲', '甲'), {})
        self.assertEqual(evaluation.unique_lcs_pairs('甲乙', '甲丙'), {0: 0})

    def test_unique_matching_agrees_with_exhaustive_small_alignments(self):
        def all_alignments(reference, hypothesis, i=0, j=0):
            yield ()
            for h in range(i, len(hypothesis)):
                for r in range(j, len(reference)):
                    if hypothesis[h] == reference[r]:
                        for tail in all_alignments(reference, hypothesis, h + 1, r + 1):
                            yield ((h, r),) + tail
        strings = [''.join(value) for length in range(4) for value in itertools.product('ab', repeat=length)]
        for reference in strings:
            for hypothesis in strings:
                paths = list(all_alignments(reference, hypothesis))
                best = max(map(len, paths))
                optimal = [set(path) for path in paths if len(path) == best]
                expected = dict(set.intersection(*optimal))
                with self.subTest(reference=reference, hypothesis=hypothesis):
                    self.assertEqual(evaluation.unique_lcs_pairs(reference, hypothesis), expected)

    def test_unique_mode_compares_only_fully_aligned_token_spans(self):
        ref = [{'word': char, 'start': i, 'end': i + .5} for i, char in enumerate('甲乙丙')]
        words = [SimpleNamespace(word='甲错', start=0, end=.5),
                 SimpleNamespace(word='乙丙', start=1, end=2.5)]
        segment = SimpleNamespace(start=0, end=3, text='甲错乙丙', words=words)
        result = evaluation.compare(ref, [segment], 3, alignment='unique')
        self.assertFalse(result['exact_normalized_text'])
        self.assertEqual(result['aligned_units'], 3)
        self.assertEqual(result['unaligned_tokens'], 1)
        self.assertEqual(result['compared_tokens'], 1)
        self.assertEqual(result['mean_start_error_ms'], 0.0)
        self.assertEqual(result['mean_end_error_ms'], 0.0)

    def test_unique_mode_rejects_noncontiguous_reference_spans(self):
        ref = [{'word': char, 'start': i, 'end': i + .5} for i, char in enumerate('甲乙丙')]
        word = SimpleNamespace(word='甲丙', start=0, end=2.5)
        segment = SimpleNamespace(start=0, end=3, text='甲丙', words=[word])
        result = evaluation.compare(ref, [segment], 3, alignment='unique')
        self.assertEqual(result['aligned_units'], 2)
        self.assertEqual(result['unaligned_tokens'], 1)
        self.assertEqual(result['compared_tokens'], 0)
        self.assertIsNone(result['mean_start_error_ms'])

    def test_unique_alignment_rejects_excessive_input(self):
        with self.assertRaisesRegex(ValueError, 'supported size'):
            evaluation.unique_lcs_pairs('a' * 1001, 'a' * 1000)

    def test_batch_summary_uses_token_errors_and_reports_exclusions(self):
        errors = []
        segment = SimpleNamespace(start=0, end=1, text='甲乙', words=[
            SimpleNamespace(word='甲', start=.1, end=.4), SimpleNamespace(word='乙', start=.4, end=.8)])
        matched = evaluation.compare(self.reference, [segment], 1, errors=errors)
        mismatch = evaluation.compare(self.reference, [SimpleNamespace(start=0, end=1, text='丙',
            words=[SimpleNamespace(word='丙', start=0, end=.5)])], 1, errors=errors)
        missing = evaluation.compare(self.reference, [SimpleNamespace(start=0, end=1, text='甲', words=None)], 1, errors=errors)
        summary = evaluation.summarize_batch([matched, mismatch, missing], errors)
        self.assertEqual(summary['samples'], 3)
        self.assertEqual(summary['exact_samples'], 1)
        self.assertEqual(summary['unassessed_samples'], 2)
        self.assertEqual(summary['samples_without_compared_tokens'], 2)
        self.assertEqual(summary['observed_tokens'], 3)
        self.assertEqual(summary['unassessed_observed_tokens'], 1)
        self.assertEqual(summary['missing_word_segments'], 1)
        self.assertEqual(summary['compared_tokens'], 2)
        self.assertEqual(summary['start_error'], {'median_ms': 50.0, 'p95_nearest_rank_ms': 100.0})
        self.assertEqual(summary['end_error'], {'median_ms': 150.0, 'p95_nearest_rank_ms': 200.0})
        with self.assertRaises(ValueError):
            evaluation.summarize_batch([matched], [])
        self.assertIsNone(evaluation.summarize_batch([mismatch], [])['start_error'])

    def test_batch_p95_uses_nearest_rank_over_tokens(self):
        result = {'compared_tokens': 20, 'exact_normalized_text': True, 'invalid_tokens': 0,
                  'unaligned_tokens': 0, 'observed_tokens': 20, 'missing_word_segments': 0}
        summary = evaluation.summarize_batch([result], [(float(i), float(2 * i)) for i in range(1, 21)])
        self.assertEqual(summary['start_error'], {'median_ms': 10.5, 'p95_nearest_rank_ms': 19.0})
        self.assertEqual(summary['end_error'], {'median_ms': 21.0, 'p95_nearest_rank_ms': 38.0})

    def test_sample_failures_do_not_leak_partial_errors(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            (root / 'ok.wav').write_bytes(b'test')
            valid = {'audio_path': 'wavs-zh/ok.wav', 'duration': 1, 'mfa_words': self.reference}
            missing = {**valid, 'audio_path': 'wavs-zh/missing.wav'}
            self.assertEqual(evaluation.evaluate_sample(missing, root, lambda _: [], 'exact')[0]['code'], 'AUDIO_UNAVAILABLE')
            invalid_path = {**valid, 'audio_path': 'wavs-zh/../secret.wav'}
            self.assertEqual(evaluation.evaluate_sample(invalid_path, root, lambda _: [], 'exact')[0]['code'], 'INVALID_AUDIO_PATH')
            bad_reference = {**valid, 'mfa_words': []}
            self.assertEqual(evaluation.evaluate_sample(bad_reference, root, lambda _: [], 'exact')[0]['code'], 'INVALID_REFERENCE')
            def failed_inference(_):
                raise RuntimeError('secret transcription and path')
            failure, errors = evaluation.evaluate_sample(valid, root, failed_inference, 'exact')
            self.assertEqual(failure['code'], 'INFERENCE_FAILED')
            self.assertNotIn('secret', str(failure))
            self.assertEqual(errors, [])
            self.assertEqual(evaluation.evaluate_sample(valid, root, lambda _: [], 'exact')[0]['code'], 'NO_SPEECH')
            malformed = SimpleNamespace(start=0, end=1, text='甲乙', words=[
                SimpleNamespace(word='甲', start=.1, end=.3), SimpleNamespace(word='乙', start=None, end=.6)])
            failure, errors = evaluation.evaluate_sample(valid, root, lambda _: [malformed], 'exact')
            self.assertEqual(failure['code'], 'COMPARISON_FAILED')
            self.assertEqual(errors, [])

    def test_cli_failure_counts_and_nonzero_exit(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            (root / 'ok.wav').write_bytes(b'test')
            (root / 'broken.wav').write_bytes(b'test')
            (root / 'faster_whisper.py').write_text(
                'from types import SimpleNamespace\n'
                'class WhisperModel:\n'
                ' def __init__(self, *args, **kwargs): pass\n'
                ' def transcribe(self, path, **kwargs):\n'
                '  if path.endswith("broken.wav"): raise RuntimeError("private-path")\n'
                '  word = SimpleNamespace(word="甲", start=0.1, end=0.5)\n'
                '  return iter([SimpleNamespace(start=0, end=1, text="甲", words=[word])]), None\n', encoding='utf-8')
            manifest = root / 'manifest.jsonl'
            reference = [{'word': '甲', 'start': .1, 'end': .5}]
            manifest.write_text(''.join(json.dumps({'audio_path': f'wavs-zh/{name}', 'duration': 1,
                'mfa_words': reference}, ensure_ascii=False) + '\n' for name in ('missing.wav', 'ok.wav', 'broken.wav')),
                encoding='utf-8')
            command = [sys.executable, str(Path(evaluation.__file__)), '--manifest', str(manifest),
                       '--audio-dir', str(root), '--model', str(root), '--limit', '3', '--summary']
            env = {**os.environ, 'PYTHONPATH': str(root)}
            first = subprocess.run(command, capture_output=True, text=True, encoding='utf-8', env=env, timeout=15)
            self.assertNotEqual(first.returncode, 0)
            stopped = [json.loads(line) for line in first.stdout.splitlines()]
            self.assertEqual(stopped[0]['code'], 'AUDIO_UNAVAILABLE')
            self.assertEqual((stopped[-1]['requested_samples'], stopped[-1]['failed_samples'], stopped[-1]['not_attempted_samples']), (3, 1, 2))
            continued = subprocess.run(command + ['--continue-on-error'], capture_output=True, text=True,
                                       encoding='utf-8', env=env, timeout=15)
            self.assertNotEqual(continued.returncode, 0)
            records = [json.loads(line) for line in continued.stdout.splitlines()]
            self.assertEqual([row['status'] for row in records[:-1]], ['failed', 'ok', 'failed'])
            self.assertEqual(records[2]['code'], 'INFERENCE_FAILED')
            self.assertEqual((records[-1]['successful_samples'], records[-1]['failed_samples'], records[-1]['not_attempted_samples']), (1, 2, 0))
            self.assertEqual(records[-1]['compared_tokens'], 1)
            self.assertNotIn('private-path', continued.stdout)


if __name__ == '__main__':
    unittest.main()
