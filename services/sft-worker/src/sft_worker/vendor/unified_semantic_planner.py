"""Source-grounded planning with one optional bounded coverage pass.

Source/neighbor assembly is deliberately owned by the unmodified orchestrator.
The same concurrency-limited model wrapper used by generation handles this call.
"""
from __future__ import annotations

import json
import os
import re
import time
from typing import Any, Dict, List, Optional, Tuple

from models import TaskType
from genre_policy import GENRE_GUIDANCE
from difficulty_policy import enabled as difficulty_enabled, planning_guidance, parse_rating
from quality_policy import standalone_problem, missing_visual_reference
from adaptive_response import AdaptiveResponsePlanner
from generate_instruction import SemanticTarget, _normalize_semantic_text

# Skills, not answer lengths or superficial question-word patterns.
UNIFIED_TASKS = (
    TaskType.GROUNDED_QA, TaskType.ARGUMENT_RECONSTRUCTION,
    TaskType.COMPARATIVE_ANALYSIS, TaskType.SUMMARIZATION,
    TaskType.FAITHFUL_REWRITING, TaskType.STRUCTURED_EXTRACTION,
    TaskType.CLAIM_VERIFICATION, TaskType.GROUNDED_INFERENCE,
    TaskType.GROUNDED_COMPOSITION,
)
PASSAGE_TASKS = {TaskType.SUMMARIZATION.value, TaskType.FAITHFUL_REWRITING.value}

TASK_CONTRACTS = {
    "grounded_qa": (
        "Answer a clearly named question about the source-supported concept and relevant relations. "
        "The question must not actually demand a comparison, proof reconstruction, summary, rewrite or extraction. "
        "For an evidenced multi-part question, ask about the key relations, conditions and relevant distinctions, "
        "rather than shrinking it to a bare definition. Natural connected Persian prose; no padding."
    ),
    "argument_reconstruction": (
        "Ask explicitly to reconstruct a REAL source-attested argument, identifying its premises, "
        "conditions, attribution and conclusion; preserve objections and replies if present. "
        "Not a concept explanation with artificial premise headings."
    ),
    "comparative_analysis": (
        "Ask to compare TWO explicitly source-attested items along shared evidence-backed criteria. "
        "Response must align contrasts, not simply define two things separately. "
        "Both sides and the shared comparison criteria must have evidence."
    ),
    "summarization": (
        "Ask to summarize the PROVIDED PASSAGE on its named topic. Input passage WILL be supplied during training. "
        "Response genuinely compresses multiple supported propositions, preserving critical conditions and reasoning."
    ),
    "faithful_rewriting": (
        "Ask to rewrite the PROVIDED PASSAGE in fluent accurate Persian (or the source language). "
        "Input passage WILL be supplied during training. Keep meaning, logical scope, terminology and attribution; "
        "do not summarize, expand with new claims or answer a conceptual question."
    ),
    "structured_extraction": (
        "Ask to extract source-enumerated items, terms, categories, conditions or explicit relations. "
        "Respond with a checkable compact structured enumeration, not an explanatory essay. "
        "Use only when the learner's primary operation is extracting an explicit structure; "
        "do not turn a richer conceptual explanation into a list merely because the text contains items."
    ),
    "claim_verification": (
        "Present a PRECISE, testable proposition about the source and ask whether it is SUPPORTED, "
        "CONTRADICTED, or NOT ESTABLISHED by available evidence; explain with exact source references. "
        "Never equate 'not mentioned' with 'false'; do not fabricate negative assertions as fact. "
        "A test claim can be explicitly marked as a proposition to evaluate, not attributed to an author. "
        "Distinguish a source-contradicted claim from a merely unestablished claim."
    ),
    "grounded_inference": (
        "Ask for a limited consequence of explicitly source-attested premises; provide precisely the "
        "premises and any conditions, then a warranted conclusion. Do NOT merely reproduce an already "
        "quoted author's argument or invent a premise. A source-stated consequence remains grounded_qa "
        "or claim_verification even if you rephrase it as a yes/no conditional question. "
        "If a genuinely NEW consequence is not defensible from given evidence, omit inference."
    ),
    "grounded_composition": (
        "Ask to compose a coherent new Persian exposition integrating AT LEAST TWO DISTINCT supported "
        "points, as a natural connected text rather than a list, paraphrase, or summary. Do not invent "
        "historical claims, examples, causal links or length filler. Experimental task; select selectively."
    ),
}

VALID_ROLES = {
    'core_answer', 'definition', 'reason', 'premise', 'condition', 'distinction',
    'contrast', 'sequence', 'enumeration_item', 'objection', 'answer', 'example',
    'consequence', 'conclusion', 'claim', 'classification', 'context',
}


def _extract_json(raw: str) -> Optional[dict]:
    """Parse a full response, or preserve ONLY fully decoded target objects.

    Gemma can run out of output tokens in the middle of the final target or
    its enclosing JSON. Never reconstruct partial target fields or quotes.
    Every recovered target is still subject to all grounding/task validators.
    """
    raw = re.sub(r'^\s*```(?:json)?\s*|\s*```\s*$', '', raw or '', flags=re.I).strip()
    decoder = json.JSONDecoder()
    start = raw.find('{')
    if start < 0:
        return None
    try:
        obj, _ = decoder.raw_decode(raw, start)
        if isinstance(obj, dict):
            return obj
    except (ValueError, TypeError):
        pass
    # A truncated JSON array cannot be json.loads-ed, even when the first
    # targets are complete. Extract only complete JSON objects inside the
    # explicitly named targets array. No regex brace-balancing or guesswork.
    match = re.search(r'"targets"\s*:\s*\[', raw)
    if not match:
        return None
    pos, rows = match.end(), []
    while pos < len(raw):
        while pos < len(raw) and raw[pos] in ' \t\r\n,':
            pos += 1
        if pos >= len(raw) or raw[pos] == ']':
            break
        if raw[pos] != '{':
            break
        try:
            row, pos = decoder.raw_decode(raw, pos)
        except (ValueError, TypeError):
            break
        if not isinstance(row, dict):
            break
        rows.append(row)
    return {'targets': rows, '_partial_json_recovery': True} if rows else None


def _attested(quote: str, source: str) -> bool:
    """Contiguous normalized quote, not bag-of-words similarity."""
    if not isinstance(quote, str) or len(quote.strip()) < 12:
        return False
    # Arabic/Persian OCR and LLM output may differ only in optional vowel
    # marks. Ignore diacritics while still requiring one contiguous excerpt.
    strip_marks = lambda x: re.sub(r'[\u064b-\u065f\u0670\u06d6-\u06ed]', '', x)
    q = _normalize_semantic_text(strip_marks(quote))
    s = _normalize_semantic_text(strip_marks(source))
    return len(q) >= 10 and q in s


def _clean(value: Any, length: int = 450) -> str:
    return re.sub(r'\s+', ' ', value).strip()[:length] if isinstance(value, str) else ''


# A topic is metadata, NOT independent evidence of a fact or inference.
# Source-attested constituents are sufficient when the model summarizes them
# with a non-verbatim heading; answer evidence/roles remain strictly verified.
_TOPIC_META_WORDS = {
    'بررسی', 'توضیح', 'مفهوم', 'موضوع', 'بحث', 'درباره', 'مورد', 'تفاوت',
    'مقایسه', 'رابطه', 'میان', 'بین', 'شرح', 'تعریف', 'دیدگاه', 'نظریه',
    'نقد', 'علت', 'دلیل', 'دلایل', 'نتیجه', 'نتایج', 'تحلیل', 'چگونگی',
    'و', 'با', 'از', 'در', 'به', 'برای', 'این', 'آن', 'های', 'یک', 'دو',
    'the', 'of', 'and', 'on', 'about', 'a', 'an', 'relation', 'analysis',
}


def _source_topic_attested(topic: str, source: str) -> bool:
    """Permit a descriptive topic assembled from attested terms, not inventions.

    The substantive topic terms MUST occur as complete tokens in source text;
    accepting a paraphrased topic never relaxes exact quote attestation.
    """
    topic_norm = _normalize_semantic_text(topic)
    source_norm = _normalize_semantic_text(source)
    if not topic_norm:
        return True
    if topic_norm in source_norm:
        return True
    content = [token for token in topic_norm.split()
               if len(token) >= 3 and token not in _TOPIC_META_WORDS]
    if not content or len(content) > 8:
        return False
    source_words = set(source_norm.split())
    return all(token in source_words for token in content)


class UnifiedSemanticPlanner:
    """One primary call produces distinct targets + task + question intent + style."""

    @staticmethod
    def active_tasks():
        experimental = os.getenv('SFT_ENABLE_GROUNDED_COMPOSITION', '0').strip().lower() in {'1','true','yes','on'}
        return tuple(t for t in UNIFIED_TASKS if experimental or t != TaskType.GROUNDED_COMPOSITION)

    @classmethod
    def build_prompt(cls, anchor_text: str, generation_context: str, max_targets: int,
                     language: str, section: str = '', allowed_tasks: Optional[list] = None,
                     repair_guidance: str = '', excluded_targets: Optional[list] = None) -> str:
        allowed = [t.value for t in cls.active_tasks() if not allowed_tasks or t.value in allowed_tasks]
        contracts = '\n'.join(f'- {name}: {TASK_CONTRACTS[name]}' for name in allowed)
        userlike_questions = (
            language.lower().startswith('fa') and
            os.getenv('SFT_USERLIKE_PERSIAN_QUESTIONS', '1').strip().lower()
            not in {'0', 'false', 'off', 'no'}
        )
        question_voice_rule = ('''
PRIMARY PERSIAN QUESTION STYLE: Write the question_blueprint as a NORMAL USER CHAT MESSAGE,
not a school exam, textbook exercise, worksheet heading, or assessment prompt.
Think of a Persian-speaking person casually asking an AI assistant for help. Keep
exact concepts and requirements, but use direct everyday words and natural sentence structure.
Ordinary, polite spoken Persian is welcome (e.g. «چیه؟», «چطوری؟», «چه فرقی دارن؟»);
clear everyday standard Persian is equally welcome. Don't make every question slangy,
and keep scholarly terminology when indispensable. Even an argument reconstruction
can be asked naturally (e.g. «این استدلال از چه مقدمه‌هایی شروع می‌کنه و چطور به نتیجه می‌رسه؟»).
BAD: «مراحل ارزیابی کیفی عملکرد دانش‌آموزان را تبیین نمایید.»
GOOD: «برای ارزیابی کار دانش‌آموزها چه مراحلی رو باید انجام بدیم؟»
BAD: «علل کاهش اثربخشی کار تیمی را بیان کنید.»
GOOD: «چرا بعضی تیم‌ها بعد از مدتی خوب با هم کار نمی‌کنن؟»
IMPORTANT OPENING DIVERSITY: Do not default to the permission opener
«می‌شه/میشه توضیح بدی ...؟» (or «لطفاً توضیح بده ...») for every chat request.
It is a VALID occasional user phrasing, never a required preamble. Prefer to start
with the real subject or a question word when the content allows: «چرا ...؟»,
«... یعنی چی؟», «چه تفاوتی ...؟», «چطور ...؟», «... درسته؟», or a concrete
source-backed request («... رو خلاصه کن», «... رو مقایسه کن»). Vary the
actual syntactic opening, not by swapping a synonym into the same template.
For distinct targets in this ONE chunk, use different natural openings when
that does not distort the task, add a fictional user situation, or lose evidence.
Do not impose percentages or quotas, and do not reject a good target for style.
These examples demonstrate REGISTER only, NEVER add facts or infer a supported question
from these examples. Questions may occasionally need technical formal phrasing;
never impose a quota or change the selected skill to satisfy a style preference.
A clear chat question is not necessarily shorter: ask for all required source-backed parts.
Prefer conversational or natural_standard question_register for ordinary requests;
use literary_fluent/formal_analytical questions only when meaningfully justified.
Answer register is INDEPENDENT: accuracy and readability outrank matching the question's colloquialness.
For ordinary explanations default to natural_standard or neutral_explanatory answers,
not ornate book prose. A literary or academic answer is still valid when it
helps communicate the material; NEVER force a fixed distribution.
BAD answer register example: «این امر موجب ارتقای اثربخشی مجموعه می‌گردد.»
GOOD answer register example: «این کار کمک می‌کند اعضا هماهنگ‌تر عمل کنند.»
These are style demonstrations, not facts licensed for any new answer.
''' if userlike_questions else '')
        if repair_guidance:
            # Avoid repeating the oversized primary planning prompt when the
            # first call made concrete but fixable formatting/source-quote errors.
            # This is a NEW bounded model call only on repairable failures.
            return f'''ONE planning call decides the semantic target and real cognitive skill.
This is ONE bounded independent rescan or evidence-repair attempt.
Look for a complete teachable fact, definition, distinction or relationship in the ANCHOR,
including its end. Prefer direct grounded QA when the source genuinely supports it.
Do not repeat or relabel an unsupported prior reasoning task.
Do NOT invent a question or fill a quota: output {{"targets":[]}} if unsupported.
Return at most 2 targets, COMPACT VALID JSON ONLY; do not write answers.
Allowed skills: {', '.join(allowed)}.
{planning_guidance()}
{GENRE_GUIDANCE}
Rejected plan defects (fix these, not facts): {repair_guidance[:900]}

COPY evidence excerpts VERBATIM from the text below. At least ONE quotation
per target MUST appear word-for-word in ANCHOR. Prefer excerpts from ANCHOR.
For an argument include separately quoted premise/reason and conclusion steps;
for comparison include the two source-attested sides and a contrast step.
For inference the conclusion MUST be new, not a paraphrase of an explicit line.
A claim-verification task needs a clear test_claim, expected_verdict, and genuine quote.
Preserve source meaning, negations, scope, conditions, attribution, and objections.
Do NOT change an argument/comparison into QA merely to satisfy the schema.
Question should sound like a natural user request, not an exam or a repeated opener.
Optional metadata such as response_style, topic and task_distinction can be omitted.

ANCHOR:
<<<ANCHOR>>>{anchor_text}<<<END ANCHOR>>>
SOURCE (permitted neighbors):
<<<SOURCE>>>{generation_context}<<<END SOURCE>>>

Output shape (only needed keys; do not pad fields):
{{"targets":[{{"task":"grounded_qa", "summary":"short supported teaching point",
"question_blueprint":"natural concrete Persian question", "topic":"source concept",
"evidence":["EXACT source quote"],
"answer_plan":[{{"role":"core_answer","evidence":"EXACT source quote","required":true}}],
"response_style":{{"question_register":"natural_standard","answer_register":"neutral_explanatory"}}}}]}}
Do not copy this example's task when another skill is better supported.
'''
        return f'''You are a rigorous curriculum designer for high-quality Persian post-training
from books of every genre and discipline, without genre preference.
ONE planning call decides the semantic target, primary cognitive skill, question intent,
response style/depth and complete evidence ordered plan for EACH selected target.
Return COMPACT VALID JSON ONLY, with at most {max_targets} targets.
{planning_guidance()}
{GENRE_GUIDANCE}
Scan the whole anchor, including its end, for distinct independently teachable
facts, definitions, actions, events, narrative relations, language phenomena, distinctions or arguments. Prefer a few complete,
evidence-backed targets over long plans. Direct grounded QA is valuable; do not
force a complex skill. A rich anchor may support several targets; a poor anchor may support zero.
Never paraphrase a covered target or invent unsupported tasks to fill slots.
Do NOT write an answer yet.
ALREADY PLANNED (exclude these intents and answer scopes):
{json.dumps(excluded_targets or [], ensure_ascii=False)}

The task families have DISTINCT SUPERVISOR-VISIBLE BEHAVIORS, not just different labels:
{contracts}

SOURCE SECTION (metadata only): {section[:160] or 'unspecified'}
ANCHOR CHUNK (every target must be materially grounded here):
<<<ANCHOR>>>
{anchor_text}
<<<END ANCHOR>>>
FULL PERMITTED SOURCE CONTEXT (neighbor context ONLY completes anchor dependencies):
<<<SOURCE>>>
{generation_context}
<<<END SOURCE>>>

QUALITY CONTRACT:
{question_voice_rule}
1. First examine the suitability of ALL allowed skills, then propose up to {max_targets} genuinely DISTINCT educational targets, not several
   shallow versions of the same question. There is NO quota. Do not allocate
   unsupported tasks; do NOT fill extra target slots merely to
   diversify labels. Give independently supported direct QA, extraction, narrative and language tasks,
   transformations, comparisons, verification and arguments equal consideration.
   Avoid near-identical variants of any task. Skill diversity must come
   from genuinely different cognitive operations, not style or labels. Grounded QA is
   appropriate for real explanations, but is not a catch-all escape from a
   well-supported comparison, argument, rewrite or nontrivial transformation.
   Never pick extraction simply because a section contains a list; the
   learner's intended operation must be extraction. 'grounded_composition' is optional.
2. Every evidence quote MUST be a CONTIGUOUS, VERBATIM excerpt from the permitted
   source; at least one excerpt must appear in the ANCHOR. Do not invent quotes.
3. Preserve author/opponent attribution, negation, modal qualifiers, exact
   definitions, conditionality, premises, conclusion, objection AND reply.
4. An argument and its conclusion or an objection and reply are an INDIVISIBLE
   learning unit. If context lacks necessary parts, OMIT the target.
5. A target requiring text transformation (summarization or faithful_rewriting)
   must explicitly request working on the PROVIDED PASSAGE; the passage is later
   supplied as training input. Other questions must name their subject and be
   fully standalone, NEVER rely on 'in the text' or unnamed authors or examples.
6. Claim verification must identify a testable proposition AND its expected
   source-based verdict (supported / contradicted / not_established). Do not
   assume every test proposition is false; a well-supported statement can be
   checked too. For inference, explicitly state what NEW conclusion is derived
   from which existing premises and why it follows; if the source already says
   that conclusion directly, prefer grounded_qa. Composition needs distinct evidence.
7. Choose question and answer REGISTER independently according to task, topic,
   and the kind of learner interaction, not a rigid quota:
   'conversational' = natural, polite spoken Persian; a learner can ask
   «این تفاوت دقیقاً چیه؟» when the concrete topic is named. A concise
   conversational answer may use normal spoken phrasing, but never sloppy
   slang, vulgarity, or filler.
   'natural_standard' = direct educated everyday Persian; neither stiff
   literary style nor marked spoken contractions.
   'neutral_explanatory' = clear modern written Persian, natural educational voice.
   For routine grounded QA favor natural_standard or neutral_explanatory ANSWERS
   over ceremonial textbook prose; plain language can still be intellectually deep.
   'literary_fluent' = elegant well-written literary Persian, where stylistically
   natural, but NOT antiquated, ornate, or exaggerated.
   'formal_analytical' = precise scholarly Persian, especially for difficult
   philosophy/theology and technical analysis.
   The DATASET needs credible examples of BOTH literary and conversational
   question-answer exchanges, alongside neutral and analytical writing.
   Do not default to the source book's register or to one exam-like question
   template. For ordinary questions favor an actual user-to-assistant message,
   not a curriculum designer addressing a class. Variation is encouraged when it makes sense; no numerical quotas
   and NO style variety at the expense of accuracy, intelligibility or skill.
   In natural/neutral answers avoid boilerplate «می‌باشد»، «می‌گردد»، «لذا».
   In conversational answers ordinary polite spoken forms are allowed, but
   avoid forced slang and overusing «آخه» or «واسه». Preserve technical terms
   and source quotations EXACT; a literary answer must not invent metaphors.
   Never use artificial 'premise/argument/conclusion' labels for plain
   exposition or repetitious padding.
8. Planned tone/format/depth are SUBORDINATE to the source. Do not prescribe
   word counts. Depth depends on genuine complexity and evidence coverage.
9. Task difference MUST be visible from the actual generated question and the
   required response behavior, not from metadata alone. The supervisor should
   recognize the task without being shown the label. A true argument has a
   source-attested inferential structure, not a marketing claim split into
   artificial premises. An inference derives a consequence rather than quoting
   an existing consequence. Prefer fewer honest tasks to mislabeled variety.
10. Prefer 1-4 brief, contiguous evidence quotes and a compact answer_plan. Every answer_plan step has exact evidence and role PLUS a short 'explain'
    instruction explaining what the learner must understand from this quote,
    and 'connection' describing how THIS step connects to the preceding one
    (empty when not applicable). Do not add unsupported facts or relations.
    Include ALL DISTINCT source-backed answer components NECESSARY to answer
    the planned question; for multi-point QA, synthesis, argument and comparison
    do not reduce a concept to a single short assertion. Extraction and atomic
    questions must stay concise. The plan is NOT a freeform reasoning trace.
11. No hidden dependency: questions may not say 'according to Figure 2-1',
    'the table above', 'in Table 3' or point to absent figures/tables. Only
    summarization and rewriting may rely on the actual supplied passage.
12. Write the target summaries, question_blueprint, and style guidance in
    {'Persian' if language == 'fa' else 'the source language'}.

Return COMPACT JSON: put "targets" array FIRST (at most {max_targets} items).
Do not output opportunity_scan. Only return meaningful, supported targets.
Required fields per target: "task", "summary", "question_blueprint",
"evidence" (short EXACT contiguous source quotes, with at least one in ANCHOR),
"answer_plan" (evidence-linked role objects){', and difficulty (rubric object)' if difficulty_enabled() else ''}. Optional (defaulted by code):
"target_id", "topic", "task_distinction", "dependency_type", "completeness",
"response_style" (question_register, answer_register; other keys optional).
For claim_verification ALSO require "test_claim" and "expected_verdict".
For grounded_inference ALSO require "inferred_conclusion" and "inference_bridge".
Do not omit these task-specific obligations.
Roles must reflect genuinely supported operations, not artificial labels:
argument_reconstruction needs separately evidenced "premise"/"reason" and
"conclusion"; comparative_analysis needs evidenced "contrast"/"distinction";
objection_answer needs both "objection" and "answer".
Example SHAPE ONLY (content is NOT source evidence):
{{"targets":[{{"task":"grounded_qa", "summary":"supported teaching point",
"topic":"named source concept", "question_blueprint":"natural Persian question",
"evidence":["EXACT contiguous quote from ANCHOR"],
"answer_plan":[{{"role":"core_answer","evidence":"EXACT contiguous quote from ANCHOR","required":true}}],
"response_style":{{"question_register":"natural_standard","answer_register":"neutral_explanatory"}}}}]}}
Never reuse example quotes or invent evidence.

'''

    def plan(self, model: Any, *, anchor_text: str, generation_context: str,
             max_targets: int, output_language: str, max_tokens: int,
             source_section: str = '', allowed_tasks: Optional[list] = None,
             _recovery_attempt: bool = False, _repair_guidance: str = '',
             _coverage_attempt: bool = False, _excluded_targets: Optional[list] = None,
             recover_empty: bool = False
             ) -> Tuple[List[Tuple[SemanticTarget, TaskType]], dict]:
        start = time.perf_counter()
        if not model:
            return [], {'accepted': False, 'reason': 'no_model'}
        # Keep each model response small even when the book permits many pairs.
        total_limit = max_targets
        per_call_limit = max(1, min(4, int(os.getenv('SFT_PLANNER_TARGETS_PER_CALL', '4'))))
        max_targets = min(total_limit, per_call_limit)
        max_tokens = min(max_tokens, max(512, int(os.getenv('SFT_PLANNER_TOKENS_PER_CALL', '5000'))))
        prompt = self.build_prompt(anchor_text, generation_context, max_targets,
                                   output_language, source_section, allowed_tasks,
                                   repair_guidance=_repair_guidance, excluded_targets=_excluded_targets)
        try:
            raw = model.generate(prompt, temperature=0.12, max_tokens=max_tokens)
        except Exception as e:
            return [], {'accepted': False, 'reason': 'model_error', 'error': type(e).__name__,
                        'llm_calls': 1, 'timing_sec': round(time.perf_counter()-start, 4)}
        payload = _extract_json(raw)
        if not payload or not isinstance(payload.get('targets'), list):
            diagnostics = {'accepted': False, 'reason': 'invalid_planner_json',
                           'raw_preview': (raw or '')[:250],
                           'timing_sec': round(time.perf_counter()-start, 4),
                           'llm_calls': 1}
            return self._retry_if_repairable(
                model, diagnostics, anchor_text, generation_context, max_targets,
                output_language, max_tokens, source_section, allowed_tasks,
                already_retrying=(_recovery_attempt or _coverage_attempt),
            )
        assignments: List[Tuple[SemanticTarget, TaskType]] = []
        errors: List[dict] = []
        seen_ids, seen_evidence_keys = set(), set()
        valid_tasks = {t.value: t for t in self.active_tasks() if not allowed_tasks or t.value in allowed_tasks}
        for i, row in enumerate(payload['targets'][:max_targets]):
            if not isinstance(row, dict):
                continue
            task_name = _clean(row.get('task'), 70)
            if task_name not in valid_tasks:
                errors.append({'index': i, 'reason': 'unknown_or_disallowed_task', 'task': task_name})
                continue
            summary, topic = _clean(row.get('summary'), 280), _clean(row.get('topic'), 150)
            question_blueprint = _clean(row.get('question_blueprint'), 600)
            distinction = _clean(row.get('task_distinction'), 300)
            if len(summary) < 8 or len(question_blueprint) < 12:
                errors.append({'index': i, 'reason': 'missing_question_or_summary'})
                continue
            if len(distinction) < 8:
                # Descriptive metadata does not authorize a skill: the task's
                # source-evidence contract is still independently enforced.
                distinction = _clean(TASK_CONTRACTS[task_name], 220)
            if task_name not in PASSAGE_TASKS and standalone_problem(question_blueprint, '', topic):
                errors.append({'index': i, 'reason': 'context_dependent_question_blueprint'})
                continue
            # A table/figure that the trainee never receives is a broken
            # instruction, even when the generator happens to see it in context.
            if task_name not in PASSAGE_TASKS and missing_visual_reference(question_blueprint):
                errors.append({'index': i, 'reason': 'unavailable_figure_or_table'})
                continue
            if topic and not _source_topic_attested(topic, generation_context):
                errors.append({'index': i, 'reason': 'topic_not_source_attested'})
                continue
            evidence = row.get('evidence')
            if not isinstance(evidence, list):
                evidence = []
            # Valid, quoted answer-plan evidence can anchor the target when
            # the model accidentally omits the duplicate evidence list.
            evidence_from_steps = [x.get('evidence') for x in (row.get('answer_plan') or [])[:10]
                                   if isinstance(x, dict)] if isinstance(row.get('answer_plan'), list) else []
            verified_quotes = [
                _clean(x, 900) for x in (evidence[:8] + evidence_from_steps)
                if _attested(x, generation_context)
            ]
            supported = list(dict.fromkeys(verified_quotes))[:8]
            if not supported or not any(_attested(q, anchor_text) for q in supported):
                errors.append({'index': i, 'reason': 'no_verified_anchor_evidence'})
                continue
            steps_raw = row.get('answer_plan')
            steps = []
            if not isinstance(steps_raw, list):
                steps_raw = []
            for item in steps_raw[:10]:
                if not isinstance(item, dict):
                    continue
                quote = _clean(item.get('evidence'), 900)
                if not _attested(quote, generation_context):
                    continue
                role = _clean(item.get('role'), 48).lower()
                if role not in VALID_ROLES:
                    role = 'core_answer'
                if not any(_normalize_semantic_text(quote) == _normalize_semantic_text(s['evidence']) for s in steps):
                    steps.append({'role': role, 'evidence': quote,
                                  'required': item.get('required') is not False,
                                  'explain': _clean(item.get('explain'), 220),
                                  'connection': _clean(item.get('connection'), 180)})
            if not steps and (task_name in {
                'grounded_qa', 'summarization', 'faithful_rewriting'
            } or (task_name == 'structured_extraction' and len(supported) >= 2)):
                # Safely recover a plan from independently verified exact
                # source quotes. NEVER synthesize argument or inference steps.
                steps = [{'role': ('enumeration_item' if task_name == 'structured_extraction' else 'core_answer'),
                          'evidence': quote, 'required': True,
                          'explain': '', 'connection': ''} for quote in supported[:5]]
            if not steps:
                errors.append({'index': i, 'reason': 'missing_verified_answer_plan'})
                continue
            dependency = _clean(row.get('dependency_type'), 45) or 'self_contained'
            roles = {x['role'] for x in steps if x['required']}
            if dependency == 'argument_chain' or task_name == 'argument_reconstruction':
                if not ('conclusion' in roles and bool(roles & {'reason','premise','condition'})):
                    errors.append({'index': i, 'reason': 'incomplete_argument'})
                    continue
            if dependency == 'objection_answer' and not {'objection', 'answer'} <= roles:
                errors.append({'index': i, 'reason': 'incomplete_objection_reply'})
                continue
            if task_name == 'comparative_analysis' and not (roles & {'contrast', 'distinction'}):
                errors.append({'index': i, 'reason': 'missing_comparison_evidence'})
                continue
            if task_name == 'grounded_inference' and len(steps) < 2:
                errors.append({'index': i, 'reason': 'insufficient_inference_evidence'})
                continue
            if task_name == 'grounded_inference':
                inferred = _clean(row.get('inferred_conclusion'), 420)
                bridge = _clean(row.get('inference_bridge'), 420)
                if not inferred or not bridge:
                    errors.append({'index': i, 'reason': 'no_explicit_inferential_difference'})
                    continue
                # Exact direct statements are QA, not inference. This guard is
                # intentionally narrow: entailment itself is assessed by LLM.
                if _normalize_semantic_text(inferred) in _normalize_semantic_text(generation_context):
                    errors.append({'index': i, 'reason': 'conclusion_explicit_in_source'})
                    continue
            if task_name == 'claim_verification':
                claim = _clean(row.get('test_claim'), 420)
                verdict = _clean(row.get('expected_verdict'), 32)
                if not claim or verdict not in {'supported','contradicted','not_established'}:
                    errors.append({'index': i, 'reason': 'missing_claim_or_verdict_plan'})
                    continue
                # A single verbatim quote CAN establish/contradict an atomic
                # test claim. 'Not established' is stricter: a lone passage
                # cannot by itself prove the entire source leaves it open.
                if verdict == 'not_established' and len(steps) < 2:
                    errors.append({'index': i, 'reason': 'insufficient_not_established_context'})
                    continue
            if task_name in {'summarization', 'grounded_composition'} and len(steps) < 2:
                errors.append({'index': i, 'reason': 'insufficient_distinct_evidence'})
                continue
            style = row.get('response_style') or {}
            if not isinstance(style, dict):
                style = {}
            required_style = ('voice','organization','formatting','depth_rationale','explanation_flow','question_scope')
            # Style is optional presentation metadata, not source evidence.
            # Missing style must not discard a fully grounded educational item.
            style_defaults = {
                'voice': 'فارسی طبیعی و دقیق', 'organization': 'از نکته اصلی به شواهد',
                'formatting': 'متن روان؛ فهرست فقط در صورت نیاز',
                'depth_rationale': 'به اندازه شواهد معتبر',
                'explanation_flow': 'ترتیب شواهد معتبر',
                'question_scope': summary,
            }
            style = {**style_defaults, **{k: v for k, v in style.items() if _clean(v)}}
            target_id = re.sub(r'[^a-zA-Z0-9_-]', '_', _clean(row.get('target_id'), 80)) or f'target_{i:02d}'
            if target_id in seen_ids:
                target_id = f'{target_id}_{i:02d}'
            # High-confidence duplicate pruning: same evidence AND same skill.
            key = (task_name, tuple(sorted(_normalize_semantic_text(s) for s in supported)))
            if key in seen_evidence_keys:
                errors.append({'index': i, 'reason': 'duplicate_target'})
                continue
            seen_ids.add(target_id)
            seen_evidence_keys.add(key)
            plan = {k: _clean(style[k], 400) for k in required_style}
            # Optional for backward compatibility with old planner outputs.
            allowed_registers = {'conversational', 'natural_standard', 'neutral_explanatory', 'literary_fluent', 'formal_analytical'}
            plan['question_register'] = (style.get('question_register') if style.get('question_register') in allowed_registers else 'neutral_explanatory')
            plan['answer_register'] = (style.get('answer_register') if style.get('answer_register') in allowed_registers else 'neutral_explanatory')
            # Evidence-linked instructional coverage survives the one-call
            # planner and is passed to generation and the EXISTING judge.
            plan['coverage_items'] = [
                {'role': step['role'], 'evidence': step['evidence'],
                 'explain': step['explain'], 'connection': step['connection']}
                for step in steps if step['required']
            ]
            plan['essential_elements'] = [step['explain'] for step in steps
                                          if step['required'] and step['explain']][:8]
            plan['test_claim'] = _clean(row.get('test_claim'), 420) if task_name == 'claim_verification' else ''
            plan['expected_verdict'] = _clean(row.get('expected_verdict'), 32) if task_name == 'claim_verification' else ''
            plan['inferred_conclusion'] = _clean(row.get('inferred_conclusion'), 420) if task_name == 'grounded_inference' else ''
            plan['inference_bridge'] = _clean(row.get('inference_bridge'), 420) if task_name == 'grounded_inference' else ''
            plan['provenance'] = 'unified_llm'
            target = SemanticTarget(
                target_id=target_id, summary=summary, topic=topic, evidence=supported[:6],
                recommended_tasks=[task_name], dependency_type=dependency,
                completeness=_clean(row.get('completeness'), 45) or 'complete',
                anchor_supported=True, answer_plan=steps,
                question_blueprint=question_blueprint,
                task_distinction=distinction, response_plan=plan,
                difficulty_plan=parse_rating(row.get("difficulty"), "planner") if difficulty_enabled() else None,
            )
            assignments.append((target, valid_tasks[task_name]))
        rejection_counts = {reason: sum(1 for item in errors if item.get('reason') == reason)
                            for reason in sorted({item.get('reason') for item in errors})}
        diagnostics = {'accepted': bool(assignments), 'reason': 'ok' if assignments else 'no_valid_targets',
                       'planned_rows': len(payload['targets']), 'accepted_targets': len(assignments),
                       'rejections': errors[:15], 'rejection_counts': rejection_counts,
                       'partial_json_recovery': bool(payload.get('_partial_json_recovery')),
                       'timing_sec': round(time.perf_counter()-start, 4),
                       'max_tokens': max_tokens, 'targets_per_call': max_targets,
                       'total_target_limit': total_limit, 'llm_calls': 1,
                       'unified_one_llm_call': True,
                       'opportunity_scan': payload.get('opportunity_scan', [])[:12] if isinstance(payload.get('opportunity_scan'), list) else []}
        # One bounded independent coverage pass; every new row runs through the
        # same evidence and task validation. Never force a nonempty plan.
        if assignments and len(assignments) < total_limit and not (_recovery_attempt or _coverage_attempt) and os.getenv('SFT_COVERAGE_PASS', '1') != '0':
            excluded = [{'question': t.question_blueprint, 'summary': t.summary,
                         'task': task.value, 'evidence': t.evidence,
                         'difficulty_band': (t.difficulty_plan or {}).get('band', 'unrated')} for t, task in assignments]
            extra, extra_diag = self.plan(
                model, anchor_text=anchor_text, generation_context=generation_context,
                max_targets=min(per_call_limit, total_limit-len(assignments)), output_language=output_language,
                max_tokens=max_tokens, source_section=source_section, allowed_tasks=allowed_tasks,
                _coverage_attempt=True, _excluded_targets=excluded,
            )
            initial_count = len(assignments)
            questions = {_normalize_semantic_text(t.question_blueprint) for t, _ in assignments}
            evidence_keys = {(task.value, tuple(sorted(_normalize_semantic_text(e) for e in t.evidence)))
                             for t, task in assignments}
            for target, task in extra:
                question = _normalize_semantic_text(target.question_blueprint)
                key = (task.value, tuple(sorted(_normalize_semantic_text(e) for e in target.evidence)))
                if question in questions or key in evidence_keys:
                    continue
                target.target_id = f'coverage_{len(assignments):02d}'
                while target.target_id in {t.target_id for t, _ in assignments}:
                    target.target_id += '_new'
                assignments.append((target, task))
                questions.add(question)
                evidence_keys.add(key)
            diagnostics.update(coverage_pass_attempted=True,
                               coverage_targets_added=len(assignments)-initial_count,
                               coverage_pass=extra_diag, accepted_targets=len(assignments),
                               planned_rows=diagnostics['planned_rows']+extra_diag.get('planned_rows', 0),
                               llm_calls=1+extra_diag.get('llm_calls', 1), unified_one_llm_call=False,
                               timing_sec=round(time.perf_counter()-start, 4))
            for reason, count in extra_diag.get('rejection_counts', {}).items():
                diagnostics['rejection_counts'][reason] = diagnostics['rejection_counts'].get(reason, 0) + count
        from collections import Counter
        diagnostics["planned_difficulty_counts"] = dict(Counter(
            str(t.difficulty_plan["score"]) if t.difficulty_plan else "unrated" for t, _ in assignments))
        if assignments or _coverage_attempt or _recovery_attempt:
            return assignments, diagnostics
        # For a structurally usable anchor, an empty plan deserves one compact
        # independent scan. The model may still return zero; all evidence and
        # task checks below remain mandatory. Never relabel a failed complex task.
        if recover_empty and not payload['targets']:
            return self._retry_if_repairable(
                model, diagnostics, anchor_text, generation_context, max_targets,
                output_language, max_tokens, source_section, allowed_tasks,
                already_retrying=False,
            )
        if not payload['targets']:
            return assignments, diagnostics
        # Retry only when the model attempted concrete targets but made a
        # repairable formatting/evidence-quotation mistake. Do not force a
        # target from an empty source, or retry genuine unsupported reasoning.
        retryable = {'missing_question_or_summary', 'no_verified_anchor_evidence',
                     'missing_verified_answer_plan', 'topic_not_source_attested',
                     'context_dependent_question_blueprint'}
        repairable_rows = any(
            item.get('reason') in retryable
            and isinstance(item.get('index'), int)
            and item['index'] < len(payload['targets'])
            and isinstance(payload['targets'][item['index']], dict)
            and payload['targets'][item['index']].get('task') in {
                'grounded_qa', 'structured_extraction', 'summarization',
                'faithful_rewriting', 'claim_verification', 'comparative_analysis'
            }
            # Missing premises/conclusions never get silently synthesized.
            and not (item.get('reason') == 'missing_verified_answer_plan'
                     and payload['targets'][item['index']].get('task') == 'comparative_analysis'
                     and not payload['targets'][item['index']].get('answer_plan'))
            for item in errors
        )
        if repairable_rows or recover_empty:
            return self._retry_if_repairable(
                model, diagnostics, anchor_text, generation_context, max_targets,
                output_language, max_tokens, source_section, allowed_tasks,
                already_retrying=_recovery_attempt,
            )
        return assignments, diagnostics

    def _retry_if_repairable(self, model: Any, initial: dict, anchor_text: str,
                             generation_context: str, max_targets: int,
                             output_language: str, max_tokens: int,
                             source_section: str, allowed_tasks: Optional[list],
                             already_retrying: bool = False
                             ) -> Tuple[List[Tuple[SemanticTarget, TaskType]], dict]:
        if (already_retrying or os.getenv('SFT_UNIFIED_PLANNER_RECOVERY_RETRY', '1').strip().lower()
                in {'0', 'false', 'off', 'no'}):
            return [], initial
        brief_reasons = sorted({str(item.get('reason', 'unknown'))
                                for item in initial.get('rejections', [])})
        repair_guidance = ', '.join(brief_reasons) or initial.get('reason', 'invalid_json')
        recovered, result = self.plan(
            model, anchor_text=anchor_text, generation_context=generation_context,
            max_targets=min(max_targets, 2), output_language=output_language,
            max_tokens=max_tokens, source_section=source_section,
            allowed_tasks=allowed_tasks, _recovery_attempt=True,
            _repair_guidance=repair_guidance,
        )
        # Keep original rejection reason when recovery also yields zero, so
        # monitoring does not hide the primary failure mode.
        result = dict(result)
        result.update({
            'recovery_attempted': True, 'initial_reason': initial['reason'],
            'initial_rejections': initial.get('rejections', [])[:8],
            'initial_raw_preview': initial.get('raw_preview', ''),
            'llm_calls': 1 + result.get('llm_calls', 1),
            'planned_rows': initial.get('planned_rows', 0) + result.get('planned_rows', 0),
            'unified_one_llm_call': False,
        })
        if not recovered:
            result['recovery_reason'] = result.get('reason')
            result['reason'] = initial['reason']
            result['rejections'] = (initial.get('rejections', []) + result.get('rejections', []))[:20]
        counts = dict(initial.get('rejection_counts', {}))
        for key, value in result.get('rejection_counts', {}).items():
            counts[key] = counts.get(key, 0) + value
        result['rejection_counts'] = counts
        return recovered, result
