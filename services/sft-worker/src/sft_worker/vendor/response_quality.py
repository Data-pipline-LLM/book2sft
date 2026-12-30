"""Fail-closed, evidence-traceable source and argument integrity quality gate.

A language model supplies semantic assessments; deterministic verification only checks
that every quoted evidence span exists in the actual provided source. A verified
quote is *not* by itself proof of entailment: the semantic verdict remains necessary.
"""
import hashlib
import json
import os
import re
from typing import Any, Dict, Optional, Tuple


def _json(text):
    text = re.sub(r'^\s*```(?:json)?|```\s*$', '', text or '', flags=re.I).strip()
    i, j = text.find('{'), text.rfind('}')
    if i < 0 or j <= i:
        return None
    try:
        obj = json.loads(text[i:j + 1])
        return obj if isinstance(obj, dict) else None
    except (ValueError, TypeError):
        return None


def _normalized(s):
    return re.sub(r'\s+', ' ', str(s or '')).strip()


def source_fingerprint(source):
    return hashlib.sha256((source or '').encode('utf-8')).hexdigest()


def _evidence_ledger(verdict, source):
    """A claim must have an exact, substantial source quote; no invented citations."""
    claims = verdict.get('claim_evidence')
    if not isinstance(claims, list) or not claims:
        return None, 'missing_claim_evidence'
    if len(claims) > 32:
        return None, 'too_many_claims_for_audit'
    normalized_source = _normalized(source)
    ledger = []
    for row in claims:
        if not isinstance(row, dict):
            return None, 'invalid_evidence_entry'
        claim, quote = row.get('claim'), row.get('source_quote')
        if not isinstance(claim, str) or not claim.strip():
            return None, 'empty_claim'
        if not isinstance(quote, str) or len(_normalized(quote)) < 8:
            return None, 'insufficient_quote'
        located = normalized_source.find(_normalized(quote))
        if located < 0:
            return None, 'quote_not_in_source'
        ledger.append({'claim': claim.strip()[:600], 'source_quote': quote.strip()[:1200],
                       'normalized_source_offset': located})
    return ledger, None


def _development_gap_ledger(verdict, source):
    """Only accept a missing-detail diagnosis if its supporting quote exists.

    This guards against a style judge requesting unrelated or invented expansion.
    Semantic relevance still needs LLM assessment; exact quotations alone do not
    prove that expanding an answer would be correct.
    """
    gaps = verdict.get('development_gaps', [])
    if not isinstance(gaps, list) or len(gaps) > 8:
        return None, 'invalid_development_gaps'
    if not gaps:
        return [], None if verdict.get('depth_sufficient') is True else 'missing_grounded_depth_gap'
    verified = []
    normalized_source = _normalized(source)
    for item in gaps:
        if not isinstance(item, dict):
            return None, 'invalid_development_gap_entry'
        quote = item.get('source_quote')
        explanation = item.get('needed_explanation')
        if not isinstance(quote, str) or len(_normalized(quote)) < 8:
            return None, 'missing_development_quote'
        if not isinstance(explanation, str) or not explanation.strip():
            return None, 'missing_development_reason'
        offset = normalized_source.find(_normalized(quote))
        if offset < 0:
            return None, 'development_quote_not_in_source'
        verified.append({'source_quote': quote.strip()[:1200],
                         'needed_explanation': explanation.strip()[:350],
                         'normalized_source_offset': offset})
    return verified, None


def _judge(model, instruction, response, source, steps, task, require_task_audit=False,
           task_plan=None):
    # Keep evidence and planner intentions separate: the model must verify the
    # claimed link, not merely trust the planner's 'explain' suggestion.
    requirements = '\n'.join(
        '- source: ' + str(x.get('evidence', '')) +
        (' | coverage intent: ' + str(x.get('explain', '')) if x.get('explain') else '') +
        (' | proposed connection: ' + str(x.get('connection', '')) if x.get('connection') else '')
        for x in steps if x.get('required', True)
    )[:6400]
    task_plan = task_plan if isinstance(task_plan, dict) else {}
    planned_distinction = str(task_plan.get('task_distinction') or '')[:300]
    planned_blueprint = str(task_plan.get('question_blueprint') or '')[:550]
    planned_style = task_plan.get('style') or {}
    if not isinstance(planned_style, dict):
        planned_style = {}
    planned_verdict = str(planned_style.get('expected_verdict') or '')[:40]
    inferred_conclusion = str(planned_style.get('inferred_conclusion') or '')[:350]
    inferred_bridge = str(planned_style.get('inference_bridge') or '')[:350]
    new_task = require_task_audit and task in {
        'grounded_qa', 'argument_reconstruction', 'comparative_analysis',
        'summarization', 'faithful_rewriting', 'structured_extraction',
        'claim_verification', 'grounded_inference', 'grounded_composition',
    }
    skill_guard = (
        "AUDIT THE ACTUAL QUESTION and RESPONSE, not just their task label. "
        "instruction_quality_pass=false for vague, unclear, unnatural, generic "
        "or source-dependent questions lacking the promised source passage. "
        "task_alignment_pass=false if the requested cognitive operation is not "
        "clearly and genuinely performed: comparison must align evidenced criteria; "
        "argument reconstruction must present an actual source-attested inference "
        "with premises, qualifications and conclusion; do NOT invent formal "
        "premises for purely descriptive or instructional prose; "
        "verification must give a justified supported/contradicted/not-established verdict; "
        "inference must derive a genuinely NEW consequence, neither directly "
        "stated NOR merely a SEMANTIC PARAPHRASE of a source statement, "
        "and must be warranted without added premises; "
        "do not relabel an ordinary causal QA answer as inference; "
        "rewriting must preserve "
        "source meaning; summary must compress; composition must integrate distinct "
        "source-backed points; extraction must be precisely checkable. "
        "Reject a normal QA answer disguised as another skill merely by adding headings. "
        "The question itself should sound like a REAL user asking for help, not a school exam. Professional and scholarly questions are appropriate when the topic genuinely warrants them. "
        "A numbered table or diagram referenced but absent from the actual training "
        "input makes instruction_quality_pass=false even when the answer is correct. "
        "Respect the distinction between 'not established' and 'contradicted'."
    ) if new_task else ''
    prompt = f'''You are auditing an educational answer against the exact supplied source. Be skeptical.
Closed-world policy: NO external knowledge. Distinguish a source's author's claims,
quoted positions, objections, rebuttals, assumptions, modality, definitions, conditions,
and conclusions. Preserve necessary inference dependencies and the scope of every claim.
Don't invent formal argument labels for descriptive material. A longer answer is only
better when supported distinct information improves completeness.

First independently split ALL substantive statements in ANSWER into atomic claims,
including all substantive introductions, explanations, and conclusions. For EACH claim,
provide a short VERBATIM contiguous SOURCE quote supporting it. Quotes must be exact
source substrings, not paraphrases; do not cite the question or coverage plan instead.
If a claim has no support, mark fidelity_pass=false and include it with an empty quote.
No valid answer has unsupported implications, reversed conditions, a broadened conclusion,
misattributed views, or missing necessary premises. Assess if the question's necessary
parts are all answered, and whether natural explanatory flow is clear. No mandatory intro,
headings, or conclusion; prefer grounded connected prose when justified by complexity.
STYLE REVIEW WITHOUT A NEW HARD REJECTION CRITERION: flag formulaic,
excessively ornate, ungrammatical or unsuitable language in the issues list.
In particular, note if an otherwise valid instruction sounds like a teacher
issuing an exam command rather than an ordinary Persian user asking an assistant.
A single standard/formal question is not itself an error. This is diagnostic,
not grounds for rejecting source-correct pairs or adding a revision call.
Accept polite spoken Persian («چیه؟» in a naturally phrased question),
natural standard, clear instructional Persian, elegant literary writing, and
precise formal analysis when they fit the subject. Do not automatically flag
an individual colloquial word, or treat a literary style as universally better.
Avoid overusing stiff boilerplate («می‌باشد»، «می‌گردد») or gratuitous slang
fillers («آخه»). The instruction and response need not share one register.
Exact source quotations and technical terms are exempt from style changes.

SEPARATE DEPTH AUDIT: 'complete' means the question's parts are answered;
'depth_sufficient' means their relevant, DISTINCT, SOURCE-SUPPORTED relations
are actually explained in a way a learner can understand, not just named.
For explanation/analysis and multi-evidence questions, a terse list or asserted
conclusion is NOT sufficiently developed when the relevant source supports
conditions, causal or inferential dependencies, definitions, or distinctions that
are necessary for understanding the requested relation. CHECK EVERY REQUIRED
source-verified plan element against the RESPONSE; a mention without explaining
its necessary relation is insufficient for a genuine multi-part question.
A short correct assertion must NOT pass depth merely because it is truthful
when the question explicitly asks how multiple distinct ideas connect. Require these links to
be made explicit in accurate, readable connected prose. Do NOT reward sheer length.
For atomic factual QA, extraction, or intrinsically brief text, a concise answer
can be fully sufficient: NEVER demand a filler introduction, new example or long
essay. For summarization, the answer must still be shorter than the source.

If depth_sufficient=false, provide 1-5 specific development_gaps as VERBATIM,
contiguous SOURCE quotations that explain precisely what relevant source-backed
part of the EXISTING QUESTION needs to be developed. No gaps based only on
unrelated neighboring material, external knowledge, or imagined examples.
If there are no legitimate source-backed gaps, depth_sufficient MUST be true.

For grounded_inference, INDEPENDENTLY classify the generated conclusion as:
'direct' (already said verbatim/in similar words), 'paraphrase' (same meaning
with different wording), 'derived' (genuinely new consequence warranted by
stated premises), or 'unsupported'. Provide inference_source_status,
inference_entailment_pass and inference_assumptions_absent. A grounded_inference
passes task_alignment_pass ONLY when status='derived', entailment is valid,
and no extra premise is needed. Do not trust Planner or prior Critic opinions.

{skill_guard}
Return ONLY JSON:
{{"fidelity_pass":true/false,"argument_integrity_pass":true/false,
 "instruction_quality_pass":true/false,"task_alignment_pass":true/false,
 "inference_source_status":"direct|paraphrase|derived|unsupported|not_applicable",
 "inference_entailment_pass":true/false,"inference_assumptions_absent":true/false,
 "complete":true/false,"flow_good":true/false,"depth_sufficient":true/false,
 "claim_evidence":[{{"claim":"...","source_quote":"exact original text"}}],
 "development_gaps":[{{"source_quote":"exact original text","needed_explanation":"what must be clarified for this question"}}],
 "issues":["..."]}}
A nonargument text can pass argument_integrity_pass when no unsupported reasoning is imposed.
If ANY answer claim is ungrounded set fidelity_pass=false. If an inferential link,
quantifier, attribution, or condition was changed set argument_integrity_pass=false.
If unable to account for all substantive claims, report failure rather than guess.

TASK: {task}
PLANNER BLUEPRINT (not evidence): {planned_blueprint}
INTENDED DISTINCT SKILL (not evidence): {planned_distinction}
EXPECTED CLAIM VERDICT (independently verify): {planned_verdict or 'not specified'}
PROPOSED INFERENCE CONCLUSION (independently verify): {inferred_conclusion or 'not specified'}
PROPOSED INFERENCE CONNECTION (independently verify): {inferred_bridge or 'not specified'}
If the expected verdict or proposed inference differs from what the SOURCE entails,
FAIL task_alignment_pass. Planner metadata never overrides source truth.
TRAINING INPUT: {'the source passage is supplied to the user for the text transformation' if task in ('summarization', 'faithful_rewriting') else 'standalone question without the source passage'}
QUESTION: {instruction[:1500]}
ANSWER: {response[:12000]}
REQUIRED ANSWER PLAN (NOT an independent evidence source):\n{requirements}
SOURCE OF TRUTH:\n{source[:18000]}'''
    max_tokens = int(os.getenv('SFT_FIDELITY_JUDGE_MAX_TOKENS', '1900'))
    verdict = _json(model.generate(prompt, temperature=0, max_tokens=max_tokens))
    if not verdict or any(type(verdict.get(k)) is not bool for k in
                          ('fidelity_pass', 'argument_integrity_pass', 'complete', 'flow_good', 'depth_sufficient')):
        return None
    if new_task and any(type(verdict.get(k)) is not bool for k in ('instruction_quality_pass', 'task_alignment_pass')):
        return None
    if task == 'grounded_inference' and new_task:
        if verdict.get('inference_source_status') not in ('direct', 'paraphrase', 'derived', 'unsupported') or any(
            type(verdict.get(k)) is not bool for k in ('inference_entailment_pass', 'inference_assumptions_absent')
        ):
            # A missing independent inference audit is not a pass.
            return None
        if (verdict['inference_source_status'] != 'derived'
                or not verdict['inference_entailment_pass']
                or not verdict['inference_assumptions_absent']):
            verdict['task_alignment_pass'] = False
    ledger, issue = _evidence_ledger(verdict, source)
    verdict['evidence_verified'] = issue is None
    verdict['evidence_issue'] = issue
    verdict['verified_claims'] = ledger or []
    verdict.pop('claim_evidence', None)
    development_gaps, gap_issue = _development_gap_ledger(verdict, source)
    verdict['development_gaps_verified'] = gap_issue is None
    verdict['development_gap_issue'] = gap_issue
    verdict['verified_development_gaps'] = development_gaps or []
    verdict.pop('development_gaps', None)
    return verdict


def assess_and_revise(model: Any, pair: Any, *, source: str, required_steps: list,
                      task: str, validator: Any, expected_language: Optional[str],
                      max_tokens: int = 4096) -> Tuple[Optional[Any], Dict[str, Any]]:
    report: Dict[str, Any] = {'status': 'unchecked', 'source_sha256': source_fingerprint(source)}
    try:
        first = _judge(model, pair.instruction, pair.response, source, required_steps, task,
                       require_task_audit=bool(pair.metadata.get("unified_task_plan")),
                       task_plan=pair.metadata.get("unified_task_plan"))
        if first is None:
            report['status'] = 'judge_unavailable'
            return None, report
        if first.get('instruction_quality_pass') is False or first.get('task_alignment_pass') is False:
            report.update(status='rejected_task_or_question', verdict=first)
            return None, report
        if not all(first[k] for k in ('fidelity_pass', 'argument_integrity_pass', 'evidence_verified')):
            report.update(status='rejected_fidelity', verdict=first)
            return None, report
        if first['complete'] and first['flow_good'] and first['depth_sufficient']:
            report.update(status='accepted', verdict=first)
            return pair, report
        # A request to make a short answer longer must have its own verified
        # source evidence. Otherwise a style preference could inject new facts.
        if not first['depth_sufficient'] and not first['development_gaps_verified']:
            report.update(status='depth_gap_unverified', verdict=first)
            return None, report
        req = '\n'.join(str(x.get('evidence', '')) for x in required_steps if x.get('required', True))[:5000]
        gaps = first.get('verified_development_gaps', [])
        prompt = f'''Revise ONLY the ANSWER, keeping the exact question unchanged.
Treat SOURCE as a CLOSED WORLD. Preserve author's position vs quoted viewpoints,
necessary premises, valid inferential order, conditions, modality, exceptions,
and objections with their replies when present. Never add new evidence, invented
examples, implications, conclusions or causal links. If evidence does not allow
longer prose, remain concise. When the source supports distinct details, make
those connections explicit through coherent paragraphs. Begin with a short
substantive orientation only when useful, and avoid mechanical headings and filler.
Return ONLY JSON with string fields instruction and response.
QUESTION: {pair.instruction}
OLD ANSWER: {pair.response}
ISSUES: {json.dumps(first.get('issues', [])[:10], ensure_ascii=False)}
SOURCE-VERIFIED DEVELOPMENT GAPS (expand only if relevant to this question):
{json.dumps(gaps[:5], ensure_ascii=False)}
REQUIRED PLAN (not additional source evidence):\n{req}
SOURCE:\n{source[:18000]}'''
        revised = _json(model.generate(prompt, temperature=0.15, max_tokens=max_tokens))
        if not revised or revised.get('instruction') != pair.instruction or not isinstance(revised.get('response'), str) or not revised['response'].strip():
            report.update(status='revision_invalid', first=first)
            return None, report
        old_response = pair.response
        pair.response = revised['response'].strip()
        # Same instruction, revised answer: run every content guard, not self-dedup.
        valid, reason = validator.validate_with_reason(pair, source, expected_language, check_duplicate=False)
        second = _judge(model, pair.instruction, pair.response, source, required_steps, task,
                        require_task_audit=bool(pair.metadata.get("unified_task_plan")),
                       task_plan=pair.metadata.get("unified_task_plan")) if valid else None
        if valid and second and all(second[k] for k in
                                   ('fidelity_pass', 'argument_integrity_pass', 'evidence_verified', 'complete', 'flow_good', 'depth_sufficient')) and second.get('instruction_quality_pass', True) and second.get('task_alignment_pass', True):
            report.update(status='revised_verified', first=first, final=second)
            return pair, report
        pair.response = old_response
        report.update(status='revision_rejected', initial=first,
                      validation=reason if not valid else 'judge_failure', final=second)
        return None, report
    except Exception as exc:
        report.update(status='judge_error', error=type(exc).__name__)
        return None, report
