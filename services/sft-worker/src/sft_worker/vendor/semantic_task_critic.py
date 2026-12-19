"""Independent, batched, source-grounded skill critic before SFT generation.

Exactly one LLM request inspects ALL proposed targets for a chunk. The caller
passes the same concurrency-limited model as the planner and generator; there
is no per-target critic request or added service. Fail closed on invalid audits.
"""
from __future__ import annotations

import json
import re
import time
from collections import Counter
from typing import Any, Dict, List, Optional, Tuple

from unified_semantic_planner import _extract_json, _clean


class SemanticTaskCritic:
    """Approve up to *max_targets* candidates only after independent source review."""

    @staticmethod
    def build_prompt(anchor_text: str, source: str, candidates: list, max_targets: int) -> str:
        # The critic sees the SOURCE again; planner statements are NOT evidence.
        candidate_specs = []
        for target, task in candidates:
            plan = target.response_plan or {}
            candidate_specs.append({
                'target_id': target.target_id,
                'task': task.value,
                'topic': target.topic,
                'summary': target.summary,
                'question_blueprint': target.question_blueprint,
                'task_distinction': target.task_distinction,
                'evidence': target.evidence[:6],
                'answer_plan': (target.answer_plan or [])[:10],
                'inferred_conclusion': plan.get('inferred_conclusion', ''),
                'inference_bridge': plan.get('inference_bridge', ''),
                'test_claim': plan.get('test_claim', ''),
                'expected_verdict': plan.get('expected_verdict', ''),
            })
        return f'''You are an INDEPENDENT and skeptical Persian SFT curriculum auditor.
The planner's labels, claimed implications and interpretations are NOT facts.
Read the source independently. Do not use external knowledge. One audit request
must evaluate ALL candidates; never request another model call per candidate.

ANCHOR CHUNK (selected teaching targets must rely materially on it):
<<<ANCHOR>>>
{anchor_text[:4200]}
<<<END ANCHOR>>>
PERMITTED SOURCE (neighboring text only completes anchor dependencies):
<<<SOURCE>>>
{source[:6800]}
<<<END SOURCE>>>
CANDIDATES (untrusted suggestions, NOT independent evidence):
{json.dumps(candidate_specs, ensure_ascii=False, separators=(',', ':'))}

AUDIT EACH candidate independently and then select at most {max_targets} truly
valuable DISTINCT skills, possibly fewer or zero. There are NO skill quotas.
Be especially alert to QA/extraction being selected merely because easy;
keep source-attested summarization, rewriting, verification, comparison or
reasoning when they teach genuinely distinct capabilities. Do not force any.
If a text genuinely supports just one skill, select just that skill: NO
quotas, imagined comparisons, invented premises or false inferences.
Compare cognitive OPERATION and evidence, not labels, length or cosmetic
phrasing. If eligible candidates are similarly strong, prefer complementary
operations over repeated QA/extraction on the same evidence. Keep concise
factual extraction when that truly is the only justified operation.
Question and answer register may independently be polite conversational,
natural standard, neutral-explanatory, elegant literary or formal-analytical.
Keep natural style diversity where credible: do not force exam prose, forbid
all spoken Persian, or fabricate ornate literary explanations. The source and
intended cognitive operation always take precedence; no style quotas.
The intended question must be easy to ask as a REAL Persian user-to-assistant message,
not an exam instruction. Natural everyday phrasing is preferable for ordinary
questions. Judge the proposed COGNITIVE OPERATION and evidence, not the exact
sentence style: bookish blueprints can be rewritten downstream without changing
their meaning. Do not reject valid tasks solely for a formal blueprint.
Other than summarization and faithful_rewriting (which receive their SOURCE
PASSAGE as training input), it MUST be understandable without the book, a
missing image/table, references such as 'this text', or an unnamed author.
Source evidence must cover the requested cognitive operation, not just words.
Preserve negations, conditions, author attribution, objections and rebuttals.

SPECIAL INFERENCE AUDIT — enforce BOTH tests:
(1) EXPLICITNESS: Is the proposed conclusion directly stated in the SOURCE,
    a mere semantic paraphrase, a genuinely derived non-explicit consequence,
    or not warranted? A causal relation already stated by the author is NOT a
    new inference, even if the words are different.
(2) ENTAILMENT: Does the derived conclusion follow from stated premises and
    conditions WITHOUT an extra assumption, stronger quantifier, reversal,
    or unexplained jump? Do not mistake a plausible guess for entailment.
Mark inference_explicitness as exactly one of:
'direct', 'paraphrase', 'derived', 'unsupported'.
For grounded_inference ONLY 'derived' + premises_entail=true +
unsupported_assumption=false can be selected. Otherwise REJECT; do not silently
rename an inference to QA because its question/plan would become inconsistent.

For EVERY candidate, provide ONE decision object, using the exact target_id.
The booleans must reflect INDEPENDENT judgments. A candidate is eligible only
if source_support, question_feasible, task_correct and skill_distinctive are
ALL true. For claim_verification additionally require verdict_correct=true.
For non-inference tasks, inference_explicitness='not_applicable',
premises_entail=false, unsupported_assumption=false.
For non-verification tasks, verdict_correct=true.
Return ONLY compact JSON, no prose:
{{"decisions":[{{"target_id":"existing id", "source_support":true,
 "question_feasible":true,"task_correct":true,"skill_distinctive":true,
 "inference_explicitness":"not_applicable|direct|paraphrase|derived|unsupported",
 "premises_entail":false,"unsupported_assumption":false,
 "verdict_correct":true,"reason":"brief source-grounded justification"}}],
 "selected_target_ids":["existing approved id, ranked by quality/diversity"],
 "missed_opportunities":[{{"task":"optional task family", "reason":"short diagnostic only; do NOT invent a target"}}]}}
Audit as many candidates as possible; selected IDs must be among eligible
VALID candidate decisions. Do not invent new target IDs or alter task labels.
A missing/invalid decision is NOT approved; it must not cancel valid reviews
of other candidates.
'''

    def review(self, model: Any, *, anchor_text: str, source: str,
               candidates: List[Tuple[Any, Any]], max_targets: int,
               max_tokens: int = 2200) -> Tuple[List[Tuple[Any, Any]], Dict[str, Any]]:
        start = time.perf_counter()
        if not model or not candidates:
            return [], {'accepted': False, 'reason': 'no_model_or_candidates', 'candidates': len(candidates)}
        prompt = self.build_prompt(anchor_text, source, candidates, max_targets)
        try:
            raw = model.generate(prompt, temperature=0, max_tokens=max_tokens)
        except Exception as exc:
            return [], {'accepted': False, 'reason': 'critic_model_error', 'error': type(exc).__name__,
                        'duration_sec': round(time.perf_counter()-start, 4)}
        payload = _extract_json(raw)
        if not isinstance(payload, dict) or not isinstance(payload.get('decisions'), list) or not isinstance(payload.get('selected_target_ids'), list):
            return [], {'accepted': False, 'reason': 'critic_invalid_json',
                        'raw_preview': str(raw or '')[:200],
                        'duration_sec': round(time.perf_counter()-start, 4)}
        by_id = {t.target_id: (t, task) for t, task in candidates}
        if len(by_id) != len(candidates):
            return [], {'accepted': False, 'reason': 'non_unique_candidate_ids'}
        audits: Dict[str, dict] = {}
        invalid_rows: List[dict] = []
        flags = ('source_support', 'question_feasible', 'task_correct',
                 'skill_distinctive', 'premises_entail',
                 'unsupported_assumption', 'verdict_correct')
        allowed_explicitness = ('not_applicable', 'direct', 'paraphrase', 'derived', 'unsupported')
        for row in payload['decisions']:
            if not isinstance(row, dict) or not isinstance(row.get('target_id'), str):
                invalid_rows.append({'reason': 'invalid_critic_decision'})
                continue
            tid = row['target_id']
            if tid not in by_id or tid in audits:
                invalid_rows.append({'reason': 'unknown_or_duplicate_critic_id', 'target_id': tid})
                continue
            if any(type(row.get(flag)) is not bool for flag in flags):
                invalid_rows.append({'reason': 'critic_missing_boolean', 'target_id': tid})
                continue
            if row.get('inference_explicitness') not in allowed_explicitness:
                invalid_rows.append({'reason': 'critic_missing_inference_audit', 'target_id': tid})
                continue
            audits[tid] = row
        missing = sorted(set(by_id) - set(audits))
        # Never approve an unaudited or malformed candidate. A partial
        # well-formed audit may still have individually confirmed targets.
        selections = payload['selected_target_ids']
        if len(selections) != len(set(map(str, selections))):
            return [], {'accepted': False, 'reason': 'critic_invalid_selection_size'}
        invalid_selection_ids = [tid for tid in selections if not isinstance(tid, str) or tid not in by_id]
        if invalid_selection_ids:
            return [], {'accepted': False, 'reason': 'critic_selected_unknown_id'}
        # The critic may have proposed more than the budget. Keep the ranked
        # prefix instead of failing the entire chunk; NEVER add unselected IDs.
        selections = selections[:max_targets]
        approved = []
        rejections = []
        for tid, (target, task) in by_id.items():
            if tid not in audits:
                rejections.append({'target_id': tid, 'task': task.value,
                                   'reason': 'critic_missing_valid_decision'})
                continue
            row = audits[tid]
            accepted = all(row[key] for key in ('source_support','question_feasible','task_correct','skill_distinctive'))
            if task.value == 'claim_verification':
                accepted = accepted and row['verdict_correct']
            if task.value == 'grounded_inference':
                accepted = (accepted and row['inference_explicitness'] == 'derived'
                            and row['premises_entail'] and not row['unsupported_assumption'])
            elif row['inference_explicitness'] != 'not_applicable':
                accepted = False
            if tid in selections and not accepted:
                rejections.append({'target_id': tid, 'task': task.value,
                                   'reason': 'selected_without_passing_audit'})
            elif not accepted:
                rejections.append({'target_id': tid, 'task': task.value,
                                   'reason': _clean(row.get('reason'), 260) or 'critic_rejected'})
            elif tid not in selections:
                rejections.append({'target_id': tid, 'task': task.value,
                                   'reason': 'eligible_not_selected'})
        for tid in selections:
            if tid not in audits:
                continue
            target, task = by_id[tid]
            row = audits[tid]
            passed = all(row[key] for key in ('source_support','question_feasible','task_correct','skill_distinctive'))
            if task.value == 'grounded_inference':
                passed = passed and row['inference_explicitness'] == 'derived' and row['premises_entail'] and not row['unsupported_assumption']
            if task.value == 'claim_verification':
                passed = passed and row['verdict_correct']
            if task.value != 'grounded_inference':
                passed = passed and row['inference_explicitness'] == 'not_applicable'
            if passed:
                target.response_plan['semantic_critic'] = {
                    'verified': True, 'reason': _clean(row.get('reason'), 260),
                    'inference_explicitness': row['inference_explicitness'],
                    'premises_entail': row['premises_entail'],
                }
                approved.append((target, task))
        opportunities = payload.get('missed_opportunities', [])
        if not isinstance(opportunities, list):
            opportunities = []
        return approved, {
            'accepted': bool(approved), 'reason': ('critic_partial_audit' if missing or invalid_rows else ('ok' if approved else 'critic_selected_none')),
            'candidates_reviewed': len(audits), 'candidates_submitted': len(candidates),
            'missing_ids': missing, 'invalid_decisions': invalid_rows[:12],
            'selected_targets': len(approved),
            'candidate_task_counts': dict(Counter(task.value for _,task in candidates)),
            'selected_task_counts': dict(Counter(task.value for _,task in approved)),
            'rejections': rejections,
            'missed_opportunities': opportunities[:8],
            'audit_details': [{'target_id': tid, 'task': by_id[tid][1].value,
                               'source_support': audits[tid]['source_support'],
                               'question_feasible': audits[tid]['question_feasible'],
                               'task_correct': audits[tid]['task_correct'],
                               'skill_distinctive': audits[tid]['skill_distinctive'],
                               'inference_explicitness': audits[tid]['inference_explicitness'],
                               'premises_entail': audits[tid]['premises_entail'],
                               'unsupported_assumption': audits[tid]['unsupported_assumption'],
                               'verdict_correct': audits[tid]['verdict_correct']}
                              for tid in audits],
            'duration_sec': round(time.perf_counter()-start, 4),
            'one_call_for_all_candidates': True,
        }
