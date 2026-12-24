"""Offline candidate-selection comparison: rules, vector recall and optional reranker.

Supports two input styles for each sample:
1. Precomputed candidate arms in the sample's "arms" object (e.g. exported from a
   real pipeline run). These are scored directly without invoking any model.
2. Local generation: pass --rules-arm and/or --vector-arm / --ollama-arm on the CLI
   (or local_arms to evaluate()). Rules uses planner.select; vector arms reorder
   rule-eligible topic windows by cosine similarity (built-in deterministic hashing
   baseline, or a local sentence-transformers directory loaded with
   local_files_only=True — never downloaded); the ollama arm uses loopback Ollama
   via packages/planner/local_reranker.py (CUTFLOW_RERANK_MODEL) and records
   fallbackToRules when it degrades. Local arm names must not collide with arm
   names already present in the manifest's precomputed "arms".

Scores are MECHANICAL overlap proxies (IoU against reference intervals, keyword
match, duration delta) plus runtime. They are NOT human blind review and cannot by
themselves prove semantic relevance or meaning preservation.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import math
import re
import sys
import time
import unicodedata
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / 'packages' / 'planner'))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from planner import Sentence, normalize, select  # noqa: E402
import blind_eval  # noqa: E402


def cosine(a: list[float], b: list[float]) -> float:
    dot = sum(x * y for x, y in zip(a, b))
    na = math.sqrt(sum(x * x for x in a))
    nb = math.sqrt(sum(y * y for y in b))
    return dot / (na * nb) if na > 0 and nb > 0 else 0.0


class HashingVectorizer:
    """Deterministic token-hashing baseline (offline, zero dependencies).

    Explicitly a lexical/hashing baseline, not a trained semantic model.
    """
    name = 'hashing-baseline'
    nonSemantic = True

    def __init__(self, dim: int = 512):
        if type(dim) is not int or not 64 <= dim <= 65536:
            raise ValueError('dim must be between 64 and 65536')
        self.dim = dim

    def encode(self, texts: list[str]) -> list[list[float]]:
        vectors = []
        for text in texts:
            vec = [0.0] * self.dim
            norm_text = unicodedata.normalize('NFKC', text).casefold()
            tokens = re.findall(r'[a-z0-9]+', norm_text)
            for block in re.findall(r'[\u4e00-\u9fff]+', norm_text):
                tokens.extend(block[i:i + 2] for i in range(max(0, len(block) - 1)))
            for token in tokens:
                digest = hashlib.blake2b(token.encode('utf-8'), digest_size=8).digest()
                index = int.from_bytes(digest[:4], 'big') % self.dim
                sign = 1.0 if digest[4] & 1 else -1.0
                vec[index] += sign
            vectors.append(vec)
        return vectors


class SentenceTransformersVectorizer:
    """Local sentence-transformers embeddings loaded strictly from a local folder."""
    nonSemantic = False

    def __init__(self, model_dir: Path):
        model_dir = Path(model_dir)
        if not model_dir.is_dir():
            raise FileNotFoundError(f'Local embedding model directory does not exist: {model_dir}')
        try:
            from sentence_transformers import SentenceTransformer
        except ImportError as exc:
            raise RuntimeError('sentence-transformers is not installed; install it locally or use precomputed arms') from exc
        self.name = f'sentence-transformers:{model_dir.name}'
        self.model = SentenceTransformer(str(model_dir.resolve()), local_files_only=True)

    def encode(self, texts: list[str]) -> list[list[float]]:
        if not texts:
            return []
        matrix = self.model.encode(texts, normalize_embeddings=False)
        return [list(map(float, row)) for row in matrix]


def overlap_iou(a_start: int, a_end: int, b_start: int, b_end: int) -> float:
    inter = max(0, min(a_end, b_end) - max(a_start, b_start))
    union = max(a_end, b_end) - min(a_start, b_start)
    return inter / union if union > 0 else 0.0


def best_overlap(candidate: dict, references: list[tuple[int, int]]) -> float:
    return max(overlap_iou(candidate['inMs'], candidate['outMs'], r[0], r[1]) for r in references)


def candidate_text(cand: dict, sentences: list[dict]) -> str:
    return ''.join(s['text'] for s in sentences if s['endMs'] > cand['inMs'] and s['startMs'] < cand['outMs'])


def score_candidates(candidates: list[dict], sample: dict, iou_threshold: float = 0.5) -> dict:
    if not 0 < iou_threshold <= 1:
        raise ValueError('iou_threshold must be in (0, 1]')
    sentences = sample['sentences']
    keyword = normalize(sample['requiredKeyword'])
    scored = []
    for cand in candidates:
        in_ms, out_ms = cand['inMs'], cand['outMs']
        duration_ms = out_ms - in_ms
        best = best_overlap(cand, sample['reference'])
        text_norm = normalize(candidate_text(cand, sentences))
        has_kw = (keyword in text_norm) if keyword else True
        duration_ok = 20000 <= duration_ms <= 75000
        passed_overlap = best >= iou_threshold
        scored.append({
            'inMs': in_ms, 'outMs': out_ms, 'durationMs': duration_ms,
            'bestReferenceIoU': round(best, 4), 'overlapPass': passed_overlap,
            'keywordMatched': has_kw, 'durationInBounds': duration_ok,
            'usableProxy': bool(passed_overlap and has_kw and duration_ok),
        })
    count = len(scored)
    return {
        'candidateCount': count,
        'overlapPassCount': sum(item['overlapPass'] for item in scored),
        'usableProxyCount': sum(item['usableProxy'] for item in scored),
        'sampleHit': any(item['usableProxy'] for item in scored),
        'keywordSatisfiedRate': (sum(item['keywordMatched'] for item in scored) / count) if count else None,
        'candidates': scored,
    }


def make_vector_reorder(vectorizer, sentences: list[Sentence]):
    """Build a reorder callback for planner.select using vector similarity."""
    sentence_texts = [s.text for s in sentences]
    sentence_vectors = vectorizer.encode(sentence_texts)

    def reorder(request: dict) -> list[str]:
        query_text = request.get('topic', '')
        if request.get('requiredKeyword'):
            query_text += ' ' + request['requiredKeyword']
        query_vec = vectorizer.encode([query_text])[0]
        scores = []
        for index, window in enumerate(request['windows']):
            ids = [s['id'] for s in window['sentences']]
            index_by_id = {s.id: i for i, s in enumerate(sentences)}
            vectors = [sentence_vectors[index_by_id[sid]] for sid in ids if sid in index_by_id]
            if vectors:
                mean_vec = [sum(v[i] for v in vectors) / len(vectors) for i in range(len(vectors[0]))]
            else:
                mean_vec = vectorizer.encode([' '.join(s['text'] for s in window['sentences'])])[0]
            sim = cosine(query_vec, mean_vec)
            scores.append((-sim, index, window['id']))
        scores.sort()
        return [item[2] for item in scores]
    _ = sentence_texts
    return reorder


def run_local_arm(arm_spec: dict, sample: dict, vectorizer=None, reranker=None) -> tuple[list[dict], dict]:
    sentences = [Sentence(s['id'], s['startMs'], s['endMs'], s['text']) for s in sample['sentences']]
    kind = arm_spec.get('type', 'rules')
    ranking_info: dict = {}
    start = time.monotonic()
    fallback = False
    if kind == 'rules':
        candidates = select(sentences, sample['topic'], sample['targetSec'], sample.get('requiredKeyword', ''),
                            ranking_info=ranking_info)
    elif kind == 'vector':
        if vectorizer is None:
            raise RuntimeError('Vector arm requires a configured vectorizer')
        candidates = select(sentences, sample['topic'], sample['targetSec'], sample.get('requiredKeyword', ''),
                            reorder=make_vector_reorder(vectorizer, sentences), ranking_info=ranking_info)
        # Vector similarity reorders rule-eligible windows; track that topic filter is still lexical.
        ranking_info['vectorRecallScope'] = 'reorders rule-eligible topic windows'
    elif kind == 'ollama':
        if reranker is None:
            raise RuntimeError('Ollama arm requires a configured LocalReranker (CUTFLOW_RERANK_MODEL / PORT)')
        candidates = select(sentences, sample['topic'], sample['targetSec'], sample.get('requiredKeyword', ''),
                            reorder=reranker.rank, ranking_info=ranking_info)
        fallback = ranking_info.get('mode') == 'rules_fallback'
    else:
        raise ValueError(f'Unsupported arm type: {kind}')
    elapsed_ms = round((time.monotonic() - start) * 1000, 3)
    meta = {'kind': kind, 'elapsedMs': elapsed_ms, 'rankingMode': ranking_info.get('mode', 'rules'),
            'fallbackToRules': fallback}
    return candidates, meta


def build_local_vectorizer(spec: dict | None):
    if not spec:
        return None
    backend = spec.get('backend', 'hashing')
    if backend == 'hashing':
        return HashingVectorizer(int(spec.get('dim', 512)))
    if backend == 'sentence-transformers':
        model = spec.get('model')
        if not isinstance(model, str) or not model:
            raise ValueError('sentence-transformers backend requires a local "model" path')
        return SentenceTransformersVectorizer(Path(model))
    raise ValueError(f'Unsupported vector backend: {backend}')


def evaluate(manifest_path: Path, local_arms: list[dict] | None = None,
             vectorizer=None, reranker=None, iou_threshold: float = 0.5,
             min_samples: int = 1) -> dict:
    manifest = json.loads(manifest_path.read_text(encoding='utf-8-sig'))
    # Validate sample identities/topics/transcripts/references via blind_eval's sample checks
    # while allowing precomputed-only manifests to omit top-level "arms" lists.
    raw_samples = manifest.get('samples') if isinstance(manifest, dict) else None
    if not isinstance(raw_samples, list) or not (min_samples <= len(raw_samples) <= blind_eval.MAX_SAMPLE_COUNT):
        raise ValueError(f'manifest needs between {min_samples} and {blind_eval.MAX_SAMPLE_COUNT} samples')
    local_arms = list(local_arms or [])
    local_names = {a['name'] for a in local_arms}
    if len(local_names) != len(local_arms):
        raise ValueError('Arm names in local_arms must be unique')

    prepared_samples = []
    arm_names = None
    for raw in raw_samples:
        # Build a single-arm dummy wrapper for reuse of strict sample validation,
        # or pass real precomputed arms if present.
        raw_arms = raw.get('arms')
        validation_arms = raw_arms if (isinstance(raw_arms, dict) and raw_arms) else {
            '__validate__': [{'inMs': raw['reference']['inMs'], 'outMs': raw['reference']['outMs']}]
            if isinstance(raw.get('reference'), dict) else raw['reference'][0]
        }
        dummy = dict(raw, arms=validation_arms)
        checked = blind_eval.validate_manifest({'samples': [dummy]}, manifest_path.resolve().parent, min_samples=1)
        sample = checked['samples'][0]
        combined: dict[str, tuple[list[dict], dict]] = {}
        if isinstance(raw_arms, dict) and raw_arms:
            for arm_name, candidates in sample['arms'].items():
                if arm_name in local_names:
                    raise ValueError(f'Sample {sample["id"]}: precomputed arm "{arm_name}" collides with a local arm name')
                combined[arm_name] = (candidates, {'source': 'precomputed'})
        for arm_spec in local_arms:
            cands, meta = run_local_arm(arm_spec, sample, vectorizer=vectorizer, reranker=reranker)
            combined[arm_spec['name']] = (cands, meta)
        if not combined:
            raise ValueError(f'Sample {sample["id"]} has no candidates and no local_arms were configured')
        current_names = set(combined.keys())
        if arm_names is None:
            arm_names = current_names
        elif current_names != arm_names:
            raise ValueError(f'Sample {sample["id"]} produced a different arm set: {sorted(current_names)} vs {sorted(arm_names)}')
        prepared_samples.append((sample, combined))

    sorted_arms = sorted(arm_names)
    results = {name: [] for name in sorted_arms}
    meta_by_arm = {name: [] for name in sorted_arms}
    for sample, combined in prepared_samples:
        for name in sorted_arms:
            cands, meta = combined[name]
            item = {'sampleId': sample['id'], **score_candidates(cands, sample, iou_threshold=iou_threshold)}
            results[name].append(item)
            meta_by_arm[name].append(meta)

    summary = {}
    total = len(prepared_samples)
    for name in sorted_arms:
        items = results[name]
        hits = sum(1 for item in items if item['sampleHit'])
        empty = sum(1 for item in items if item['candidateCount'] == 0)
        kws = [item['keywordSatisfiedRate'] for item in items if item['keywordSatisfiedRate'] is not None]
        times = [m.get('elapsedMs') for m in meta_by_arm[name] if m.get('elapsedMs') is not None]
        fallbacks = sum(1 for m in meta_by_arm[name] if m.get('fallbackToRules'))
        summary[name] = {
            'samples': total, 'sampleHitCount': hits,
            'sampleHitRate': hits / total if total else None,
            'emptyCandidateSamples': empty,
            'meanKeywordSatisfaction': (round(sum(kws) / len(kws), 4) if kws else None),
            'meanElapsedMs': (round(sum(times) / len(times), 2) if times else None),
            'fallbackToRulesCount': fallbacks,
        }
    pairs = {}
    names = sorted_arms
    for i, left in enumerate(names):
        for right in names[i + 1:]:
            both = sum(1 for a, b in zip(results[left], results[right]) if a['sampleHit'] and b['sampleHit'])
            left_only = sum(1 for a, b in zip(results[left], results[right]) if a['sampleHit'] and not b['sampleHit'])
            right_only = sum(1 for a, b in zip(results[left], results[right]) if not a['sampleHit'] and b['sampleHit'])
            neither = total - both - left_only - right_only
            pairs[f'{left}__vs__{right}'] = {'bothHit': both, 'leftOnlyHit': left_only,
                                             'rightOnlyHit': right_only, 'neitherHit': neither}
    return {
        'iouThreshold': iou_threshold, 'sampleCount': total, 'officialBlindReview': False,
        'metricScope': ('Mechanical overlap proxy (IoU >= threshold + required keyword + 20-75s duration) and runtime only; '
                        'does not replace human blind review of cut quality, completeness or meaning reversal.'),
        'summary': summary, 'pairwiseMcNemarTable': pairs, 'samples': results,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--manifest', type=Path, required=True, help='Frozen sample manifest (UTF-8 JSON)')
    parser.add_argument('--iou-threshold', type=float, default=0.5)
    parser.add_argument('--min-samples', type=int, default=1)
    parser.add_argument('--rules-arm', action='store_true', help='Add a rules baseline arm (named "rules")')
    parser.add_argument('--vector-arm', action='store_true', help='Add a vector rerank arm')
    parser.add_argument('--vector-backend', choices=['hashing', 'sentence-transformers'], default='hashing')
    parser.add_argument('--vector-model', type=str, default=None, help='Local sentence-transformers model directory (never downloaded)')
    parser.add_argument('--ollama-arm', action='store_true', help='Add local loopback Ollama rerank arm (uses CUTFLOW_RERANK_MODEL/PORT)')
    args = parser.parse_args()

    arms = []
    vectorizer = None
    reranker = None
    if args.rules_arm:
        arms.append({'name': 'rules', 'type': 'rules'})
    if args.vector_arm:
        spec = {'backend': args.vector_backend}
        if args.vector_model:
            spec['model'] = args.vector_model
        vectorizer = build_local_vectorizer(spec)
        arms.append({'name': f'vector-{args.vector_backend}', 'type': 'vector'})
    if args.ollama_arm:
        from local_reranker import configured
        reranker = configured()
        if reranker is None:
            raise SystemExit('CUTFLOW_RERANK_MODEL is not set to a valid local model; refusing to fake an Ollama arm')
        arms.append({'name': 'ollama-rerank', 'type': 'ollama'})

    try:
        result = evaluate(args.manifest, local_arms=arms, vectorizer=vectorizer, reranker=reranker,
                          iou_threshold=args.iou_threshold, min_samples=args.min_samples)
    except (OSError, ValueError, RuntimeError) as exc:
        raise SystemExit(f'Evaluation failed: {exc}') from exc
    print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == '__main__':
    main()
