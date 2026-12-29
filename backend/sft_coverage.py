"""Deterministic, bounded second-pass scheduling (no quality relaxation)."""
from collections import Counter
import hashlib


def recovery_chunk_id(chunk_id):
    return 'coverage_v1_' + hashlib.sha256(chunk_id.encode()).hexdigest()


def pass_ordinal(chunk_count, index, recovery_targets):
    return chunk_count + index if recovery_targets is not None else index


def recovery_plan(results, selected, target, max_chunks, max_pairs_per_chunk):
    """One extra pass on low-coverage substantive chunks, ordered deterministically."""
    deficit = max(0, target - len(selected))
    if not deficit or max_chunks <= 0:
        return []
    selected_counts = Counter(str((p.get('source_pair') or {}).get('source_chunk_id') or
                                  (p.get('book2sft') or {}).get('source_chunk_id') or '') for p in selected)
    eligible = []
    for index, result in sorted(results.items()):
        if result.get('error') or result.get('chunk_outcome') in {'heuristic_reject', 'assessment_reject'}:
            continue
        meta = result.get('_book2sft') or {}
        cid = str(meta.get('chunk_id') or '')
        if not cid or selected_counts[cid] >= max_pairs_per_chunk:
            continue
        # All prior attempted questions, not just accepted ones. Do not retry
        # rejected question wording or duplicate the already-covered scope.
        excluded = []
        for pair in result.get('final_pairs') or []:
            src = pair.get('source_pair') or {}
            sm = (src.get('metadata') or {}).get('semantic_target') or {}
            q = sm.get('question_blueprint') or src.get('instruction') or (pair.get('persian') or {}).get('question')
            if q:
                excluded.append({'question': str(q)[:600], 'task': str(src.get('task_type') or '')[:80],
                                 'evidence': [str(e)[:900] for e in (sm.get('evidence') or [])[:6]]})
        eligible.append((selected_counts[cid], index, excluded[:12]))
    eligible.sort(key=lambda x: (x[0], x[1]))
    return [(index, exclusions) for _, index, exclusions in eligible[:min(deficit, max_chunks)]]


def training_pair(pair, question, answer):
    """Preserve actual text-only training input for passage-grounded samples."""
    src = pair.get('source_pair') or {}
    meta = src.get('metadata') or {}
    task = src.get('task_type') or pair.get('task_category')
    passage = meta.get('task_input_mode') == 'source_passage' or task in {'summarization', 'faithful_rewriting'}
    if not passage:
        return question, answer
    text = str(src.get('source_text') or '').strip()
    if not text:
        # Never publish a question whose required training input is missing.
        return '', ''
    return 'متن مرجع:\n' + text + '\n\nپرسش:\n' + question, answer


def add_planner_funnel(metrics, planner):
    """Sum count metrics, not timings or model output strings."""
    keys = ('unified_planner_planned_rows', 'semantic_candidates_validated',
            'semantic_targets_planned', 'parsed_pairs', 'valid_pairs', 'output_pairs',
            'unified_planner_llm_calls', 'unified_planner_unverified_topic_omitted',
            'coverage_targets_added')
    funnel = metrics.setdefault('planner_funnel', {})
    for key in keys:
        value = planner.get(key)
        if type(value) is int and value >= 0:
            funnel[key] = funnel.get(key, 0) + value
