# =============================================================================
# MODULE 2: New GENERATE INSTRUCTION
# =============================================================================
# generate_instruction.py
# =============================================================================

import json
import re
import hashlib
import random
import os
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import Any, List, Dict, Optional, Tuple
from dataclasses import dataclass
from tqdm import tqdm

from models import (
    DocumentChunk, AssessmentResult, InstructionPair,
    TaskType, Layer2Scores, Decision
)
from diversity_engine import AttributeInjector
from task_contract import task_fidelity_problem
from adaptive_response import AdaptiveResponsePlanner
from genre_policy import GENRE_GUIDANCE
from difficulty_policy import enabled as difficulty_enabled, planning_guidance, parse_rating, generation_guidance
from response_quality import assess_and_revise, source_fingerprint
from quality_policy import is_reasoning_source, standalone_problem, usable_topic, missing_visual_reference, normalize as normalize_question


PERSIAN_CHAR_RE = re.compile(r"[\u0600-\u06FF]")
LATIN_CHAR_RE = re.compile(r"[A-Za-z]")
PERSIAN_LANGUAGE_CODES = {"fa", "fa-ir", "farsi", "persian", "فارسی"}
ENGLISH_LANGUAGE_CODES = {"en", "en-us", "en-gb", "english"}


def persian_ratio(text: str) -> float:
    persian = len(PERSIAN_CHAR_RE.findall(text or ""))
    latin = len(LATIN_CHAR_RE.findall(text or ""))
    return persian / max(persian + latin, 1)


def looks_persian(text: str, threshold: float = 0.35) -> bool:
    return persian_ratio(text or "") >= threshold


def resolve_generation_language(source_language: Optional[str], text: str) -> str:
    """Generate in the source language; translation happens downstream."""
    normalized = (source_language or "").strip().lower()
    if normalized in PERSIAN_LANGUAGE_CODES:
        return "fa"
    if normalized in ENGLISH_LANGUAGE_CODES:
        return "en"
    return "fa" if looks_persian(text) else "en"


def output_language_rule(text: str, output_language: Optional[str] = None) -> str:
    language = output_language or resolve_generation_language("auto", text)
    if language == "fa":
        return (
            "HARD LANGUAGE REQUIREMENT: Write the complete Instruction and "
            "Response content in natural Persian/Farsi. Do not answer in "
            "English and do not transliterate Persian into Latin script. "
            "Only the two field labels must remain exactly in English: "
            "Instruction: and Response:."
        )
    return (
        "HARD LANGUAGE REQUIREMENT: Write the complete Instruction and "
        "Response content in natural English. Keep the two field labels "
        "exactly: Instruction: and Response:."
    )


_PERSIAN_NORMALIZE_TABLE = str.maketrans({
    "ي": "ی", "ى": "ی", "ك": "ک", "ة": "ه", "ۀ": "ه",
    "ؤ": "و", "إ": "ا", "أ": "ا", "ٱ": "ا",
})
_SEMANTIC_STOPWORDS = {
    "است", "هست", "بود", "شد", "می", "شود", "شده", "که", "و", "یا", "از", "به", "در", "را", "با", "برای",
    "این", "آن", "یک", "چه", "چیست", "کدام", "چگونه", "چرا", "طبق", "بر", "اساس", "متن", "منبع", "لطفا", "لطفاً",
    "مورد", "درباره", "بیان", "کنید", "کند", "کن", "آیا", "توان", "میتوان", "می‌توان", "the", "a", "an", "of", "to",
    "in", "is", "are", "what", "how", "why", "according", "source", "text",
}


_SEMANTIC_PUNCTUATION_RE = re.compile(r"[ـ‌\u200c\u200f\u202a-\u202e،؛؟«»]")
_SEMANTIC_NONWORD_RE = re.compile(r"[^0-9۰-۹a-z\u0600-\u06ff]+")
_SEMANTIC_WHITESPACE_RE = re.compile(r"\s+")


def _normalize_semantic_text(text: str) -> str:
    text = (text or "").translate(_PERSIAN_NORMALIZE_TABLE).lower()
    text = _SEMANTIC_PUNCTUATION_RE.sub(" ", text)
    text = _SEMANTIC_NONWORD_RE.sub(" ", text)
    return _SEMANTIC_WHITESPACE_RE.sub(" ", text).strip()


def _semantic_tokens(text: str) -> set:
    return {
        tok for tok in _normalize_semantic_text(text).split()
        if len(tok) > 1 and tok not in _SEMANTIC_STOPWORDS
    }


def _jaccard(a: set, b: set) -> float:
    if not a or not b:
        return 0.0
    return len(a & b) / max(len(a | b), 1)


def _char_ngrams(text: str, n: int = 3) -> set:
    compact = _normalize_semantic_text(text).replace(" ", "")
    if len(compact) < n:
        return {compact} if compact else set()
    return {compact[i:i+n] for i in range(len(compact) - n + 1)}


def instruction_similarity(a: str, b: str) -> float:
    """Cheap Persian-aware similarity used only for obvious duplicate pruning."""
    token_sim = _jaccard(_semantic_tokens(a), _semantic_tokens(b))
    char_sim = _jaccard(_char_ngrams(a), _char_ngrams(b))
    return max(token_sim, 0.65 * char_sim + 0.35 * token_sim)


def pair_similarity(a: InstructionPair, b: InstructionPair) -> float:
    qsim = instruction_similarity(a.instruction, b.instruction)
    asim = _jaccard(_semantic_tokens(a.response), _semantic_tokens(b.response))
    base = 0.75 * qsim + 0.25 * asim
    ta = str((a.metadata.get("semantic_target", {}) or {}).get("target_id") or "")
    tb = str((b.metadata.get("semantic_target", {}) or {}).get("target_id") or "")
    if ta and ta == tb and a.task_type == b.task_type:
        base = max(base, 0.96)
    # Labels alone cannot establish skill diversity. Keep differently labelled
    # pairs only when their questions/answers actually diverge. The same target
    # may correctly support distinct explanation and argument-analysis skills.
    if a.task_type != b.task_type:
        identical = (_normalize_semantic_text(a.instruction) == _normalize_semantic_text(b.instruction)
                     and _normalize_semantic_text(a.response) == _normalize_semantic_text(b.response))
        if identical:
            return 1.0
        if qsim >= 0.83 and asim >= 0.80:
            return max(base, 0.92)
        if ta and ta == tb and qsim >= 0.72 and asim >= 0.88:
            return max(base, 0.90)
        return base
    return min(base, 1.0)


def deduplicate_generated_pairs(pairs: List[InstructionPair], threshold: float = 0.88) -> Tuple[List[InstructionPair], List[Dict[str, Any]]]:
    """Remove only high-confidence semantic duplicates before expensive judging.

    A lower/softer diversity decision is still made later by the orchestrator.
    This early pass exists mainly to avoid paying evaluator calls for paraphrases
    of the same question/answer target.
    """
    kept: List[InstructionPair] = []
    diagnostics: List[Dict[str, Any]] = []
    for pair in pairs:
        max_sim = 0.0
        duplicate_of = None
        for prior in kept:
            sim = pair_similarity(pair, prior)
            if sim > max_sim:
                max_sim = sim
                duplicate_of = prior.pair_id
        if max_sim >= threshold:
            diagnostics.append({
                "stage": "candidate_semantic_dedup",
                "accepted": False,
                "pair_id": pair.pair_id,
                "duplicate_of": duplicate_of,
                "similarity": round(max_sim, 4),
            })
            continue
        kept.append(pair)
    return kept, diagnostics


class TaskSelector:
    """Select task types using source affordances, not generic quality scores.

    The old selector incorrectly mapped high factual_groundedness to ANALYSIS and
    high task_suitability to HOW_TO. A good chunk can be factual without being
    analytical or procedural. This selector consumes the ContentProfile produced
    by the diversity engine and only enables tasks the source can support.
    """

    TASK_THRESHOLD = 0.55
    MAX_TASKS = 3

    def __init__(self, policy: Optional[str] = None):
        # `legacy` provides a reproducible rollback of the historical weighting.
        self.policy = (policy or os.getenv("SFT_TASK_SELECTION_POLICY", "source_balanced")).strip().lower()
        if self.policy not in {"legacy", "source_balanced"}:
            self.policy = "source_balanced"
        self.last_ranking: List[Dict[str, Any]] = []
        self.task_weights = {
            TaskType.QA: 1.00,
            TaskType.EXPLANATION: 0.95,
            TaskType.EXTRACTION: 0.80,
            TaskType.SUMMARIZATION: 0.70,
            TaskType.COMPARISON: 0.65,
            TaskType.ANALYSIS: 0.65,
            TaskType.APPLICATION: 0.45,
            TaskType.HOW_TO: 0.40,
        }

    def select(self, assessment: AssessmentResult, profile=None) -> List[TaskType]:
        self.last_ranking = []
        if profile is None:
            # Conservative backward-compatible fallback. Never invent HOW_TO or
            # APPLICATION merely because a generic quality score is high.
            tasks = [TaskType.QA]
            scores = assessment.layer2_scores
            if scores and scores.conceptual_richness >= 3.2:
                tasks.append(TaskType.EXPLANATION)
            if scores and scores.information_density >= 4.2:
                tasks.append(TaskType.EXTRACTION)
            if scores and scores.explanatory_potential >= 4.2:
                tasks.append(TaskType.SUMMARIZATION)
            return tasks[: self.MAX_TASKS]

        source_type = str(getattr(profile, "content_type", ""))
        signals = getattr(profile, "signals", {}) or {}
        suggested = {str(x).strip().lower().replace('-', '_') for x in (assessment.suggested_tasks or [])}
        # The score is SOURCE SUPPORT first, with only small deterministic
        # bonuses for an observed affordance. No global task quota or forcing.
        specialty_evidence = {
            TaskType.HOW_TO: "procedural",
            TaskType.APPLICATION: "application",
            TaskType.COMPARISON: "comparative",
            TaskType.ANALYSIS: "argumentative",
            TaskType.SUMMARIZATION: "long_enough_for_summary",
        }
        priority = {
            TaskType.HOW_TO: 8, TaskType.APPLICATION: 7, TaskType.COMPARISON: 6,
            TaskType.ANALYSIS: 5, TaskType.SUMMARIZATION: 4,
            TaskType.EXTRACTION: 3, TaskType.EXPLANATION: 2, TaskType.QA: 1,
        }
        ranked: List[Tuple[float, int, TaskType]] = []
        for task, corpus_weight in self.task_weights.items():
            support = float(profile.task_score(task))
            if support < self.TASK_THRESHOLD:
                continue
            if self.policy == "legacy":
                weight = corpus_weight
                if source_type in {"argumentative_expository", "religious_argumentative"} and task in {TaskType.EXPLANATION, TaskType.ANALYSIS}:
                    weight *= 1.25
                score = support * weight * (1.10 if task.value in suggested else 1.0)
            else:
                score = support + 0.025 * corpus_weight
                signal = specialty_evidence.get(task)
                if signal and signals.get(signal):
                    score += 0.095 if task != TaskType.SUMMARIZATION else 0.035
                if task.value in suggested:
                    score += 0.03
                # Humanistic arguments retain their complete reasoning unit;
                # they are not rewritten as procedural or hypothetical advice.
                if source_type in {"argumentative_expository", "religious_argumentative"} and task in {TaskType.EXPLANATION, TaskType.ANALYSIS}:
                    score += 0.085
            ranked.append((round(score, 4), priority[task], task))

        ranked.sort(key=lambda item: (item[0], item[1]), reverse=True)
        self.last_ranking = [
            {"task": task.value, "source_support": round(float(profile.task_score(task)), 4),
             "rank_score": score, "selected": pos < self.MAX_TASKS, "policy": self.policy}
            for pos, (score, _, task) in enumerate(ranked)
        ]
        return [task for _, _, task in ranked[: self.MAX_TASKS]]


@dataclass
class SemanticTarget:
    """One distinct teachable target anchored in the original chunk.

    ``answer_plan`` contains only source-verifiable evidence snippets plus a
    lightweight role label.  It is intentionally not a free-form chain of
    thought.  The generator uses it as a coverage plan so answers can be richer
    without giving the model permission to import outside knowledge.
    """

    target_id: str
    summary: str
    evidence: List[str]
    recommended_tasks: List[str]
    dependency_type: str = "self_contained"
    completeness: str = "complete"
    anchor_supported: bool = True
    answer_plan: Optional[List[Dict[str, Any]]] = None
    topic: str = ""
    question_blueprint: str = ""
    task_distinction: str = ""
    response_plan: Optional[Dict[str, Any]] = None
    difficulty_plan: Optional[Dict[str, Any]] = None

    def to_dict(self) -> Dict[str, Any]:
        return {
            "target_id": self.target_id,
            "summary": self.summary,
            "evidence": list(self.evidence),
            "recommended_tasks": list(self.recommended_tasks),
            "dependency_type": self.dependency_type,
            "completeness": self.completeness,
            "anchor_supported": self.anchor_supported,
            "answer_plan": [dict(x) for x in (self.answer_plan or [])],
            "topic": self.topic,
            "question_blueprint": self.question_blueprint,
            "task_distinction": self.task_distinction,
            "response_plan": dict(self.response_plan or {}),
            **({"difficulty_plan": dict(self.difficulty_plan)} if self.difficulty_plan else {}),
        }


class SemanticTargetPlanner:
    """Plan distinct semantic targets before wording questions.

    Neighbor chunks are support context only. A valid target must be introduced
    or materially supported by the anchor chunk; the neighbor context may only
    complete a split argument, list, objection/answer, definition, or conclusion.
    """

    VALID_TASKS = {t.value for t in TaskType if t != TaskType.REWRITE}

    @staticmethod
    def _extract_json(text: str) -> Optional[Dict[str, Any]]:
        text = (text or "").strip()
        candidates = [text]
        start, end = text.find("{"), text.rfind("}")
        if start >= 0 and end > start:
            candidates.append(text[start:end + 1])
        for candidate in candidates:
            try:
                obj = json.loads(candidate)
                return obj if isinstance(obj, dict) else None
            except Exception:
                continue
        return None

    @staticmethod
    def _evidence_supported(evidence: str, source: str) -> bool:
        evidence_tokens = _semantic_tokens(evidence)
        if not evidence_tokens:
            return False
        source_tokens = _semantic_tokens(source)
        # Planner evidence is requested verbatim, but OCR spacing/punctuation can
        # differ. Token coverage is a safer validation than exact substring.
        coverage = len(evidence_tokens & source_tokens) / max(len(evidence_tokens), 1)
        return coverage >= 0.82

    @classmethod
    def build_prompt(
        cls,
        anchor_text: str,
        generation_context: str,
        allowed_tasks: List[TaskType],
        max_targets: int,
        output_language: str,
        source_section: str = "",
    ) -> str:
        lang = "Persian" if output_language == "fa" else "English"
        allowed = [t.value for t in allowed_tasks]
        return f"""<start_of_turn>user
You are a semantic curriculum planner for source-grounded SFT data.
Return JSON only. Do not write questions or answers yet.

ANCHOR CHUNK (the training target MUST be materially supported here):
---
{anchor_text[:4200]}
---

SUPPORTING CONTEXT (previous/next chunk material; use only to complete a dependency):
---
{generation_context[:6800]}
---

SOURCE SECTION/TOPIC (book metadata, not a new factual claim): {source_section[:180] or "unspecified"}

Allowed task types: {json.dumps(allowed, ensure_ascii=False)}
Plan at most {max_targets} DISTINCT teachable semantic targets.
{planning_guidance()}
Keep the JSON compact. Prefer fewer COMPLETE targets to many incomplete or truncated targets.

Hard rules:
1. Every target must be introduced, asserted, asked, defined, contrasted, or reasoned about in the ANCHOR CHUNK.
2. Supporting context may complete an argument, enumeration, objection/answer, cause, definition, or conclusion that crosses the chunk boundary. Never create a target that exists only in supporting context.
3. Treat a proof, argument, or objection-and-reply as ONE indivisible teachable unit. NEVER select an isolated premise, objection number, or intermediate conclusion as its own target. If the unit is incomplete in available context, OMIT that target. If the anchor ends with a question and the next context answers it, plan the complete question+answer target.
4. If the anchor introduces a division/list and supporting context contains the members, target the complete division when pedagogically useful.
5. Distinct targets must teach different facts/concepts/relations/reasoning steps, not paraphrases of the same fact.
6. Evidence must be short VERBATIM snippets copied from the provided source context. Use 1-5 evidence snippets per target when the source genuinely contains several relevant premises, distinctions, conditions, causes, items, or conclusions. Do not manufacture extra evidence just to make an answer longer.
7. Build an answer_plan from those same VERBATIM snippets. Each answer_plan step must contain one evidence snippet, a role label, and whether that evidence is required for a complete answer. Valid roles: core_answer, definition, reason, condition, distinction, contrast, sequence, enumeration_item, objection, answer, example, consequence, conclusion.
8. answer_plan is a coverage plan, not hidden reasoning. Never put outside facts or free-form speculation in it.
9. Do not add outside knowledge, examples, analogies, interpretations, or unstated causal relations.
10. Target summaries must be in {lang}.
11. Use only allowed task types in recommended_tasks.
12. For every target, supply topic: a SPECIFIC named subject/theory/concept (e.g. نظریه وجود ذهنی, not اشکال دوم). Copy the topic from anchor/support context or the verified SOURCE SECTION; never invent a topic. Use an empty string if none can be verified.
13. For argument_chain include the supported reason/premise AND the conclusion as required answer_plan steps. For objection_answer include both the objection and its answer as required steps. Do not label an incomplete argument as self_contained.
14. The future Instruction must identify its subject without referring to the source passage, writer, unnamed objections, or examples in the text, EXCEPT summarization: its source passage will be supplied explicitly as training input.
15. Distinguish task skills, not just question wording: QA = direct factual answer; explanation = concept and its supported relations; extraction = source-stated items; comparison = at least two source-attested alternatives/criteria; analysis = supported premises/objection/reply/conclusion; summarization = condense multiple source points; how_to = source-prescribed actions in sequence; application = solve a concrete SOURCE-ATTESTED case using a stated principle and justify the choice.
16. Never recommend how_to for logical proof steps, philosophical argument stages, historical sequences, or descriptions of a method unless the source explicitly instructs a user how to carry out practical actions.
17. Never recommend application for a mere definition, listing of uses, or generic explanation. Require a source-attested use case with its constraints or a concrete worked example. Do NOT invent the case.
18. A multi-premise philosophical argument, objection+reply, or qualified conclusion must remain a single coherent unit. Do not shorten it merely for summarization, analysis, or comparison.

Return exactly this JSON shape:
{{
  "targets": [
    {{
      "target_id": "short_stable_slug",
      "summary": "what should be learned",
      "topic": "specific source-attested subject or empty string",
      "evidence": ["verbatim source snippet"],
      "answer_plan": [
        {{"role": "core_answer", "evidence": "verbatim source snippet", "required": true}},
        {{"role": "reason", "evidence": "verbatim source snippet", "required": true}}
      ],
      "recommended_tasks": ["qa", "explanation"],
      "dependency_type": "self_contained | continuation | argument_chain | enumeration | objection_answer | definition_chain | comparison_chain",
      "completeness": "complete | completed_with_neighbor",
      "anchor_supported": true
    }}
  ]
}}
<end_of_turn>
<start_of_turn>model
"""

    def plan(
        self,
        model: Any,
        anchor_text: str,
        generation_context: str,
        allowed_tasks: List[TaskType],
        max_targets: int,
        output_language: str,
        max_tokens: int = 1200,
        source_section: str = "",
    ) -> Tuple[List[SemanticTarget], Dict[str, Any]]:
        total_start = time.perf_counter()
        timings: Dict[str, float] = {
            "prompt_build_sec": 0.0,
            "llm_call_sec": 0.0,
            "json_parse_sec": 0.0,
            "target_validation_sec": 0.0,
        }
        if model is None:
            timings["total_sec"] = round(time.perf_counter() - total_start, 6)
            return [], {"accepted": False, "reason": "mock_or_no_model", "timings": timings}

        step_start = time.perf_counter()
        prompt = self.build_prompt(
            anchor_text=anchor_text,
            generation_context=generation_context,
            allowed_tasks=allowed_tasks,
            max_targets=max_targets,
            output_language=output_language,
            source_section=source_section,
        )
        timings["prompt_build_sec"] = round(time.perf_counter() - step_start, 6)

        step_start = time.perf_counter()
        raw = model.generate(prompt, temperature=0.1, max_tokens=max_tokens)
        timings["llm_call_sec"] = round(time.perf_counter() - step_start, 6)

        step_start = time.perf_counter()
        obj = self._extract_json(raw)
        timings["json_parse_sec"] = round(time.perf_counter() - step_start, 6)
        diagnostics: Dict[str, Any] = {
            "accepted": False,
            "raw_preview": raw[:700],
            "prompt_length": len(prompt),
            "max_tokens": max_tokens,
            "timings": timings,
        }
        if not obj:
            diagnostics["reason"] = "planner_json_parse_failed"
            timings["total_sec"] = round(time.perf_counter() - total_start, 6)
            return [], diagnostics

        rows = obj.get("targets", [])
        if not isinstance(rows, list):
            diagnostics["reason"] = "planner_targets_not_list"
            timings["total_sec"] = round(time.perf_counter() - total_start, 6)
            return [], diagnostics

        validation_start = time.perf_counter()
        targets: List[SemanticTarget] = []
        seen_ids = set()
        rejected_incomplete_reasoning = 0
        for index, row in enumerate(rows[:max_targets]):
            if not isinstance(row, dict):
                continue
            summary = str(row.get("summary") or "").strip()
            if len(summary) < 8:
                continue
            anchor_supported = bool(row.get("anchor_supported", True))
            if not anchor_supported:
                continue
            evidence = row.get("evidence", []) or []
            if not isinstance(evidence, list):
                evidence = [str(evidence)]
            evidence = [str(x).strip() for x in evidence if str(x).strip()]
            supported_evidence = [
                ev for ev in evidence
                if self._evidence_supported(ev, generation_context)
            ]
            if not supported_evidence:
                continue

            raw_answer_plan = row.get("answer_plan", []) or []
            if not isinstance(raw_answer_plan, list):
                raw_answer_plan = []
            valid_roles = {
                "core_answer", "definition", "reason", "condition", "distinction",
                "contrast", "sequence", "enumeration_item", "objection", "answer",
                "example", "consequence", "conclusion",
            }
            answer_plan: List[Dict[str, Any]] = []
            plan_evidence_seen = set()
            for step in raw_answer_plan[:8]:
                if not isinstance(step, dict):
                    continue
                snippet = str(step.get("evidence") or "").strip()
                if not snippet or not self._evidence_supported(snippet, generation_context):
                    continue
                role = str(step.get("role") or "core_answer").strip().lower()
                if role not in valid_roles:
                    role = "core_answer"
                key = _normalize_semantic_text(snippet)
                if key in plan_evidence_seen:
                    continue
                plan_evidence_seen.add(key)
                answer_plan.append({
                    "role": role,
                    "evidence": snippet,
                    "required": bool(step.get("required", True)),
                })

            if not answer_plan:
                answer_plan = [
                    {"role": "core_answer" if i == 0 else "reason", "evidence": ev, "required": True}
                    for i, ev in enumerate(supported_evidence[:5])
                ]

            dependency = str(row.get("dependency_type") or "self_contained")
            roles = {step["role"] for step in answer_plan if step.get("required", True)}
            # Verify structural coverage without a second LLM invocation.
            if dependency == "argument_chain" and not (
                len(answer_plan) >= 2 and "conclusion" in roles and
                bool(roles & {"reason", "condition", "distinction", "sequence"})
            ):
                rejected_incomplete_reasoning += 1
                continue
            if dependency == "objection_answer" and not (
                len(answer_plan) >= 2 and {"objection", "answer"} <= roles
            ):
                rejected_incomplete_reasoning += 1
                continue
            # Prevent a planner from disguising an isolated premise as a complete target.
            if dependency == "self_contained" and is_reasoning_source(summary) and (
                len(answer_plan) < 2 or not (roles & {"conclusion", "answer"})
            ):
                rejected_incomplete_reasoning += 1
                continue

            raw_topic = str(row.get("topic") or "").strip()
            topic = raw_topic if usable_topic(raw_topic) and (
                self._evidence_supported(raw_topic, generation_context) or
                normalize_question(raw_topic) in normalize_question(source_section)
            ) else ""

            merged_evidence: List[str] = []
            for ev in supported_evidence + [x["evidence"] for x in answer_plan]:
                key = _normalize_semantic_text(ev)
                if key and key not in {_normalize_semantic_text(x) for x in merged_evidence}:
                    merged_evidence.append(ev)

            rec = row.get("recommended_tasks", []) or []
            if not isinstance(rec, list):
                rec = [str(rec)]
            rec = [str(x).strip().lower().replace("-", "_") for x in rec]
            rec = [x for x in rec if x in self.VALID_TASKS and x in {t.value for t in allowed_tasks}]
            if not rec:
                rec = [allowed_tasks[0].value] if allowed_tasks else [TaskType.QA.value]

            raw_id = str(row.get("target_id") or f"target_{index:02d}").strip()
            normalized_id = re.sub(r"[^a-zA-Z0-9_\-]+", "_", raw_id).strip("_") or f"target_{index:02d}"
            if normalized_id in seen_ids:
                normalized_id = f"{normalized_id}_{index:02d}"
            seen_ids.add(normalized_id)

            targets.append(SemanticTarget(
                target_id=normalized_id,
                summary=summary,
                evidence=merged_evidence[:5],
                recommended_tasks=rec,
                dependency_type=dependency,
                topic=topic,
                completeness=str(row.get("completeness") or "complete"),
                anchor_supported=True,
                answer_plan=answer_plan,
                difficulty_plan=parse_rating(row.get("difficulty"), "planner") if difficulty_enabled() else None,
            ))

        timings["target_validation_sec"] = round(time.perf_counter() - validation_start, 6)
        timings["total_sec"] = round(time.perf_counter() - total_start, 6)
        diagnostics.update({
            "accepted": bool(targets),
            "target_count": len(targets),
            "rejected_incomplete_reasoning": rejected_incomplete_reasoning,
            "targets": [t.to_dict() for t in targets],
            "reason": "ok" if targets else "no_valid_planner_targets",
            "timings": timings,
        })
        return targets, diagnostics



def _userlike_opening_shape_hint(target: SemanticTarget, anchor_text: str) -> str:
    """Stable, *soft* surface-form variety without quotas, forced edits or LLM calls.

    A candidate's evidence, task and full semantic plan remain authoritative.
    Hash the actual passage along with the target identity so repeated local
    IDs such as ``target_1`` do not force the same opening across chapters.
    """
    import hashlib

    key = "|".join((str(target.target_id), str(target.topic),
                    str(target.summary), anchor_text[:320]))
    slot = int.from_bytes(hashlib.blake2s(key.encode('utf-8'), digest_size=2).digest(), 'big') % 6
    suggestions = (
        'TOPIC FIRST: Begin with the named subject, then ask the substantive question directly. No ceremonial preamble.',
        'QUESTION WORD: Begin with a fitting Persian interrogative (why/how/what/which), ONLY if it matches the task and evidence.',
        'TASK DIRECT: Phrase the real user request as a short direct action (compare, explain, list, verify, summarize, rewrite) appropriate to the actual task.',
        'PLAIN CHAT: Write like someone asking a normal question in one line. Drop introductions such as «می‌شه توضیح بدی» unless they carry meaning.',
        'CONTENT FIRST: Start with the important relationship, distinction, or factual claim; ask about it without an assistant-permission opener.',
        'FLEXIBLE: A polite permission question such as «می‌شه ...؟» is allowed when idiomatic, but do not automatically use «می‌شه توضیح بدی»; prefer a direct content-first question if it sounds equally natural.',
    )
    return ('SOFT QUESTION OPENING CUE (not a template, not a quota; ignore if unsuitable): '
            + suggestions[slot] + ' Preserve every source-backed subquestion and the selected cognitive task.')


class PromptBuilder:
    """Builds task-specific prompts for Gemma 4."""

    ANSWER_LENGTH_PROFILES: Dict[TaskType, Tuple[int, int, int]] = {
        # These are soft guidance ranges, never hard quotas.  The source decides
        # the real ceiling: a simple fact may stay short, while a multi-premise
        # philosophical explanation should be developed more fully.
        TaskType.QA: (70, 140, 220),
        TaskType.EXPLANATION: (120, 210, 320),
        # Task-specific depth makes response *skills* visibly different;
        # these remain soft ranges subordinate to full source coverage.
        TaskType.SUMMARIZATION: (55, 110, 175),
        TaskType.COMPARISON: (85, 150, 260),
        TaskType.HOW_TO: (65, 125, 220),
        TaskType.ANALYSIS: (160, 260, 380),  # protect humanistic reasoning depth
        TaskType.EXTRACTION: (30, 80, 150),
        TaskType.APPLICATION: (90, 165, 270),
        TaskType.REWRITE: (80, 160, 260),
    }

    @classmethod
    def _answer_depth_guidance(
        cls,
        task: TaskType,
        target: Optional[SemanticTarget] = None,
    ) -> str:
        low, target_words, high = cls.ANSWER_LENGTH_PROFILES.get(task, (80, 160, 260))
        plan = list((target.answer_plan or []) if target else [])
        required_points = sum(1 for step in plan if bool(step.get("required", True)))
        if required_points <= 1:
            low = max(40, int(low * 0.65))
            target_words = max(70, int(target_words * 0.72))
            high = max(120, int(high * 0.78))
        elif required_points >= 4:
            low = int(low * 1.08)
            target_words = int(target_words * 1.12)
            high = int(high * 1.10)
        return (
            f"Soft response-depth target: roughly {low}-{high} words when the source supports that depth; "
            f"aim near {target_words} words for a genuinely rich target. This is NOT a minimum-word requirement. "
            "If the source supports less, be shorter. Never add filler, repetition, examples, or facts merely to reach a length target."
        )

    @staticmethod
    def _format_prompt(system: str, user: str) -> str:
        return f"""<start_of_turn>user
{system}
<|SFT_USER_MESSAGE|>
{user}<end_of_turn>
<start_of_turn>model
"""

    @classmethod
    def build(
        cls,
        task: TaskType,
        text: str,
        n_pairs: int = 2,
        attributes: Optional[Dict] = None,
        output_language: Optional[str] = None,
    ) -> str:
        """
        Build a prompt. If `attributes` is provided, generates a dynamic
        prompt with randomized persona, audience, format, and constraints.
        Otherwise falls back to the original static template.
        """
        if attributes is not None:
            return cls._build_dynamic(
                task,
                text,
                n_pairs,
                attributes,
                output_language=output_language,
            )

        builders = {
            TaskType.EXPLANATION: cls._explanation,
            TaskType.QA: cls._qa,
            TaskType.SUMMARIZATION: cls._summarization,
            TaskType.COMPARISON: cls._comparison,
            TaskType.HOW_TO: cls._how_to,
            TaskType.ANALYSIS: cls._analysis,
            TaskType.EXTRACTION: cls._extraction,
            TaskType.APPLICATION: cls._application,
            TaskType.REWRITE: cls._rewrite,
        }

        builder = builders.get(task, cls._explanation)
        return builder(text, n_pairs)

    @classmethod
    def _build_dynamic(
        cls,
        task: TaskType,
        text: str,
        n: int,
        attrs: Dict,
        output_language: Optional[str] = None,
    ) -> str:
        """Build a source-preserving prompt with constrained diversity.

        Diversity changes presentation only. The semantic contract below is a
        hard constraint: question premises and answer claims must remain inside
        the source. If a stylistic request conflicts with that contract, the
        model must drop the style rather than invent content.
        """
        persona = attrs["persona"]
        audience = attrs["audience"]
        constraints = attrs.get("constraints", [])
        fmt = attrs.get("format", "standard_qa")
        fmt_instruction = attrs.get("format_instruction", "Plain single-turn question and answer.")
        profile = attrs.get("content_profile")

        constraint_text = "\n".join(f"- {c.prompt_addon}" for c in constraints)
        language_rule = output_language_rule(text, output_language)
        content_type = getattr(profile, "content_type", "unknown")
        answer_depth_guidance = cls._answer_depth_guidance(task)

        source_guidance = {
            "poetry_or_verse": (
                "For poetry/verse: ask only about explicit imagery, wording, events, relations, or meanings supported by the lines. "
                "Do not assert the poet's intention, psychology, biography, or a symbolic interpretation unless the source states it."
            ),
            "narrative_or_story": (
                "For narrative/story text: prefer explicit events, characters, chronology, stated motives, and strongly supported causal links. "
                "Do not invent hidden motives, future events, moral lessons, or literary interpretations."
            ),
            "religious_expository": (
                "For religious text: preserve speaker/source attribution exactly and answer from this excerpt only. Do not import doctrine, rulings, or commentary absent from the source."
            ),
            "religious_argumentative": (
                "For religious/argumentative text: preserve attribution and reconstruct only arguments explicitly present in the source; do not add outside doctrine."
            ),
            "argumentative_expository": (
                "For argumentative text: explanation/analysis must reconstruct explicit premises, objections, distinctions, and conclusions rather than invent new ones."
            ),
            "structured_list_or_toc": (
                "Do not generate page-number, table-of-contents, section-title, or catalog trivia for general SFT. If no substantive prose is available, produce no useful pair."
            ),
            "low_value_frontmatter": (
                "Do not generate questions about ISBN, publisher contacts, addresses, phone/fax/email, price, print shop, catalog numbers, copyright, or bookstore information."
            ),
        }.get(content_type, "Prefer the most substantive source-grounded knowledge in the chunk; ignore incidental publication metadata.")

        system = f"""{language_rule}

{persona.system_prompt_addon}
You must preserve the meaning and evidential limits of the source text.
The target audience is {audience}.
Do not mention prompts, datasets, SFT, DPO, training-data generation, or this task.
Do not produce hidden analysis or meta-commentary.
If a requested style would require facts, examples, history, objections, code,
or relationships that are absent from the source, ignore that style request and
produce a plain grounded answer instead."""

        user = f"""Source text:
---
{text[:6800]}
---

Source profile: {content_type}
Source-specific guidance: {source_guidance}
Task: {task.value}
TASK CONTRACT: {cls._task_contract_short(task)}
Generate exactly {n} instruction-response pairs.

SEMANTIC CONTRACT -- higher priority than style:
1. Every Instruction must be answerable entirely from the source text.
2. Do not introduce a premise that the source does not state or support.
3. Every factual claim in the Response must be supported by the source text.
4. First give the complete grounded answer. Optional style elements may only
   rephrase or illustrate that answer; they may not become the substance of it.
5. Do not infer causality, hierarchy, comparison, chronology, advantages,
   disadvantages, historical background, misconceptions, or applications unless
   the source explicitly provides the required relation.
6. If the source is a table of contents, metadata, or a list, ask about explicit
   structure/facts only; do not fabricate deeper conceptual relations.
7. Each pair must target a different supported fact, concept, relation, or
   reasoning step from the source.
8. Avoid incidental publication/contact/catalog metadata and TOC navigation.
   Substantive prices, places, names and communication details are allowed.
{GENRE_GUIDANCE}
9. Avoid greetings, praise, and filler such as "استاد", "فرزندم", "سؤال خوبی
   است" unless those words are part of the source and essential to the task.

DOMAIN-AND-SKILL RESPONSE CONTRACT (not a decorative persona):
- First classify the requested cognitive operation from TASK CONTRACT, NOT by
  a trigger word such as why/how/compare in isolation.
- Philosophy / argumentative humanities: distinguish a definition from an
  inference; for analysis preserve the order and logical dependence of EVERY
  source-required premise, qualification, objection, reply and conclusion.
  Do not turn a proof into instructions or turn a contested view into fact.
- Technology / operational sources: how_to must give executable actions in
  source order, including source-stated prerequisites and checks; do not write
  explanatory essay instead of a procedure. A conceptual passage is not how_to.
- Comparison: contrast the SAME source-supported criteria across both sides;
  do not simply give two unrelated descriptions.
- Application: use ONLY a case or conditions established by the source; state
  the relevant principle, its application to those conditions, and the result.
  Never manufacture a realistic-sounding case or outcome.
- Extraction: return only requested explicit items or attributes, not a mini essay.
- Summarization: compress the PROVIDED passage while retaining central
  qualifications and complete argument dependencies. Do not answer a generic
  knowledge question under a summarization label.
- QA: answer the bounded question directly, without defaulting to a long essay.
- Explanation: make the source-stated conceptual relations intelligible; avoid
  relabeling a definition as causal analysis.
- Adapt organization and register to the discipline and evidence, rather than
  imposing the same intro / numbered list / conclusion on every answer.
- These are output-shape rules, never permission to add unsupported content.

GROUNDED LONG-FORM RESPONSE POLICY:
- Start with a direct answer to the user's question, then develop the explanation naturally.
- Use more of the RELEVANT SOURCE, not more of the model's outside knowledge.
- When the source provides several relevant reasons, conditions, distinctions, items, or consequences, connect them into coherent prose instead of stopping after the first point.
- You may restate difficult source ideas in clearer language, but the meaning and evidential strength must not change.
- Do not pad the answer by repeating the same idea in different words.
- {answer_depth_guidance}

PRESENTATION DIVERSITY:
- Instruction voice: {persona.instruction_style}
- Audience: {audience}
- Format: {fmt}. {fmt_instruction}
{constraint_text}
- Keep exactly one user Instruction and one assistant Response per pair.
- Never write both sides of a dialogue inside the Response.
- No hashtags, blog/meta headings, or 'front/back' labels unless they are part of
  the source itself.
- {language_rule}

Before emitting each pair, silently verify:
A) removing the presentation style would still leave a complete source-grounded QA;
B) the question can be answered without outside knowledge.
If either check fails, simplify the style until both pass.

Exact output format:
Instruction: [question]
Response: [answer]

Return exactly {n} pairs and nothing else."""

        return cls._format_prompt(system, user)


    @classmethod
    def build_targeted(
        cls,
        task: TaskType,
        anchor_text: str,
        generation_context: str,
        target: SemanticTarget,
        attributes: Optional[Dict] = None,
        output_language: Optional[str] = None,
        standalone_sft: bool = True,
        repair_feedback: str = "",
        response_plan: Optional[Dict[str, Any]] = None,
    ) -> str:
        """Build one pair for one pre-planned semantic target."""
        attrs = attributes or {}
        persona = attrs.get("persona")
        audience = attrs.get("audience", "general learner")
        fmt = attrs.get("format", "standard_qa")
        fmt_instruction = attrs.get("format_instruction", "Plain single-turn question and answer.")
        constraints = attrs.get("constraints", []) or []
        language_rule = output_language_rule(anchor_text or generation_context, output_language)
        persona_addon = getattr(persona, "system_prompt_addon", "") if persona else ""
        instruction_style = getattr(persona, "instruction_style", "direct and natural") if persona else "direct and natural"
        if (target.response_plan or {}).get("provenance") == "unified_llm":
            # The single LLM planning call owns style; never inject random QA formatting.
            instruction_style = str(target.response_plan.get("voice") or "natural, precise Persian")
            fmt = str(target.response_plan.get("formatting") or "natural paragraphs")
            fmt_instruction = "Use the unique, evidence-supported skill and style plan; do not impose a generic QA template."
        register_map = {
            'conversational': 'Use natural POLITE SPOKEN Persian; normal friendly contractions and question forms are fine, but no vulgarity, forced slang, or sloppy logic.',
            'natural_standard': 'Use educated everyday Persian in a real exchange: direct, precise and accessible, without a stiff exam template.',
            'neutral_explanatory': 'Use modern clear explanatory Persian, natural and not overly academic or bureaucratic.',
            'literary_fluent': 'Use elegant, fluent literary Persian suitable for the topic; never ornate, archaic, or made-up imagery.',
            'formal_analytical': 'Use precise scholarly Persian where the source complexity warrants it; avoid inflated, formulaic phrasing.',
        }
        style_plan = target.response_plan or {}
        q_register = style_plan.get('question_register', 'neutral_explanatory')
        a_register = style_plan.get('answer_register', 'neutral_explanatory')
        q_register_note = register_map.get(q_register, register_map['neutral_explanatory'])
        a_register_note = register_map.get(a_register, register_map['neutral_explanatory'])
        userlike_questions = (
            (output_language or resolve_generation_language(None, anchor_text)).lower().startswith('fa')
            and os.getenv('SFT_USERLIKE_PERSIAN_QUESTIONS', '1').strip().lower()
            not in {'0', 'false', 'off', 'no'}
        )
        blueprint_label = (
            'question_semantic_blueprint_NOT_WORDING_TO_COPY'
            if userlike_questions else 'supervisor_reviewed_question_blueprint'
        )
        blueprint_wording_note = (
            'The blueprint describes the cognitive operation, NOT the required sentence structure; '
            'write ONE clear real-user question without copying its bookish wording.'
            if userlike_questions else
            'The blueprint describes the cognitive operation; write ONE excellent, natural, '
            'specific learner question, not a generic formula or cosmetic relabeling.'
        )
        userlike_qa_guidance = ('''
PERSIAN REAL-USER QUESTION REQUIREMENT (higher priority than blueprint wording):
- This is an ordinary user typing a message to an AI assistant, NOT a teacher writing
  an examination question or a textbook author. Write the Instruction as that USER.
- The question_blueprint is a SEMANTIC PLAN, not a writing sample. Extract its named
  concepts and required cognitive operation, then phrase the question FROM SCRATCH.
- Favor short, direct, familiar Persian syntax; use polite spoken language naturally
  when it fits: «چرا ...؟», «... چه فرقی دارن؟», «این ... یعنی چی؟».
  Standard Persian is ALSO natural; casual does not mean crude or inaccurate.
- IMPORTANT: «می‌شه/میشه توضیح بدی ...؟» is a VALID occasional user question,
  but not a default opening. Avoid the repetitive pattern «می‌شه توضیح بدی X
  دقیقاً چیه و چطوری Y؟». Begin directly with X, «چرا/چطور/چه/کدوم»، or the
  relevant task action when that is more natural. Vary the SENTENCE STRUCTURE,
  not merely polite words. No fixed distribution, no ban on «می‌شه», no style
  rejection criterion and NO rewriting the finished instruction by regex.
- Avoid school-exam formulas such as «بیان نمایید»، «تبیین کنید»، «تشریح نمایید»,
  «مورد بررسی قرار دهید» in everyday questions. Do not start all questions
  with «بر اساس ...», «برای ... چه مراحلی باید طی شود», «در خصوص ...».
- BAD: «مراحل ارزیابی کیفی عملکرد دانش‌آموزان را شرح دهید و ابزارهای آن را نام ببرید.»
  GOOD: «برای ارزیابی کار دانش‌آموزها چه مراحلی رو باید انجام بدیم و چه ابزارهایی کمک می‌کنن؟»
- BAD: «عوامل تأثیرگذار بر موفقیت کار تیمی را تبیین نمایید.»
  GOOD: «چه چیزهایی باعث می‌شه یه تیم خوب با هم کار کنه؟»
- BAD: «مقدمات و نتیجه این برهان را بازسازی کنید.»
  GOOD: «این برهان با چه مقدمه‌هایی جلو می‌ره و چطوری به نتیجه‌اش می‌رسه؟»
  The named concept/theory MUST be inserted for standalone instructions;
  the good examples above are register illustrations only, not source evidence.
- Keep question and answer styles independent: a chatty question may receive a
  precise, professional, even literary answer if the topic warrants it. But the
  RESPONSE should answer the person, not sound like a compulsory textbook excerpt.
  Favor natural_standard / neutral_explanatory responses for ordinary explanation;
  plain Persian can explain complex material with full intellectual precision.
  BAD response style: «این امر موجب ارتقای اثربخشی مجموعه می‌گردد.»
  GOOD response style: «این کار کمک می‌کند اعضا هماهنگ‌تر عمل کنند.»
  These are register examples ONLY, never facts to inject into the answer.
- Never invent missing premises/examples or lose ANY source-required subquestion
  when making the wording natural. Literary or formal questions remain allowed
  when the context actually calls for them; no fixed style quotas.
''' if userlike_questions else '')
        opening_shape_guidance = (
            _userlike_opening_shape_hint(target, anchor_text) if userlike_questions else ''
        )
        constraint_text = "\n".join(f"- {getattr(c, 'prompt_addon', str(c))}" for c in constraints)
        adaptive_guidance = AdaptiveResponsePlanner.instructions(response_plan or AdaptiveResponsePlanner.fallback())

        # Summarization trains a transformation of a supplied passage, unlike
        # standalone philosophical QA/analysis (which retain their old contract).
        source_input_task = task in {TaskType.SUMMARIZATION, TaskType.FAITHFUL_REWRITING}
        standalone_rule = (
            "The original source passage WILL be supplied in the training INPUT for this text transformation. "
            "Ask explicitly to work on the PROVIDED PASSAGE, name its topic, and perform the selected task: "
            "summarize it if summarization, or rewrite it with complete meaning preserved if faithful_rewriting. "
            "Maintain the premise-conclusion connections, objections and replies in either transformation. "
            "Never require a passage the training example will not actually contain."
            if source_input_task else
            "The Instruction must be fully standalone. Do not use vague references such as "
            "'according to the text', 'in this section', 'the above', 'the author', 'the writer', "
            "or 'some people' unless the referenced person/group/concept is explicitly named in the Instruction."
            if standalone_sft else
            "Context-dependent wording is allowed only when the source passage will be present in the training input."
        )

        task_rule = {
            TaskType.GROUNDED_QA: (
                "GROUNDED QA: Ask a natural, specific, standalone question about the named concept. "
                "Answer fully in fluent Persian with the supported necessary relations; this must NOT "
                "be a disguised argument reconstruction, summary, comparison or extraction."
            ),
            TaskType.ARGUMENT_RECONSTRUCTION: (
                "ARGUMENT RECONSTRUCTION: Request the source-attested premises, conditions and conclusion "
                "and how they connect, preserving positions, objection/reply when present. "
                "The answer MUST actually reconstruct reasoning; never invent a proof for descriptive prose."
            ),
            TaskType.COMPARATIVE_ANALYSIS: (
                "COMPARATIVE ANALYSIS: Name both attested concepts/positions and ask for an aligned "
                "comparison using corresponding supported criteria, not two detached definitions."
            ),
            TaskType.FAITHFUL_REWRITING: (
                "FAITHFUL REWRITING: Explicitly request a fluent and precise rewrite of the PROVIDED "
                "PASSAGE. Preserve full meaning, technical terms, attribution and logical qualifiers. "
                "DO NOT answer a question about it, summarize it, or expand it with outside facts."
            ),
            TaskType.STRUCTURED_EXTRACTION: (
                "STRUCTURED EXTRACTION: Ask to extract explicitly stated terms, divisions, conditions, "
                "attributes or relations into a checkable list/table. Do NOT write an essay."
            ),
            TaskType.CLAIM_VERIFICATION: (
                "CLAIM VERIFICATION: Formulate a clearly identified claim TO TEST; ask if evidence supports, "
                "contradicts or is insufficient to establish it. Give a properly qualified verdict and "
                "source-anchored explanation. Absence of mention is NOT contradiction."
            ),
            TaskType.GROUNDED_INFERENCE: (
                "GROUNDED INFERENCE: Request the warranted consequence FROM specific source-supported "
                "premises, with the exact qualifications. Show why it follows without importing premises. "
                "Distinguish inference from merely reporting an author's existing argument."
            ),
            TaskType.GROUNDED_COMPOSITION: (
                "GROUNDED COMPOSITION: Request an original coherent Persian exposition integrating "
                "multiple DISTINCT source-backed points. Explain relationships in connected prose. "
                "No generic padding, invented examples, or mere paraphrase/summary."
            ),
            TaskType.EXTRACTION: (
                "EXTRACTION RULE: Ask for a precisely identifiable list, attributes, entities, or facts explicitly stated in the source. "
                "Answer as a compact enumeration, without explanations or external examples. "
                "Do not ask an open-ended WHY question."
            ),
            TaskType.QA: (
                "QA RULE: Ask ONE standalone factual or conceptual question answerable directly from the source. "
                "Answer clearly and completely; do not turn it into a summary of the whole passage or an unsupported scenario."
            ),
            TaskType.EXPLANATION: (
                "EXPLANATION RULE: Ask WHY or HOW a named concept/principle works. Explain its meaning, "
                "conditions and source-supported relations coherently; if the source contains an argument, preserve "
                "all relevant premises and conclusions. Do not merely list extracted facts or invent examples."
            ),
            TaskType.SUMMARIZATION: (
                "SUMMARIZATION RULE: The Instruction must explicitly request a summary of the provided source passage "
                "on the named target topic (e.g., «متن ارائه‌شده درباره [موضوع] را خلاصه کنید»). "
                "The Response must be a genuinely shorter synthesis of its main claims and essential supporting distinctions. "
                "Do not turn the instruction into 'what is X?' or a generic explanation. "
                "For source arguments preserve the qualifications, necessary premises, objection/reply and conclusion "
                "in compressed but faithful form; never sever the logical chain."
            ),
            TaskType.COMPARISON: (
                "COMPARISON RULE: Explicitly name at least two source-attested concepts/methods and ask for "
                "their similarities/differences. Organize the Response by corresponding comparison criteria, "
                "not two unrelated definitions. Do not infer unstated advantages or differences."
            ),
            TaskType.ANALYSIS: (
                "ANALYSIS RULE: Ask about the logical connection, cause, objection, consequence or inferential structure "
                "of a named argument. In the Response reconstruct the source's premises, relevant distinctions, "
                "inference and conclusion in order; include objection AND reply when relevant. "
                "Do not replace reasoning with a definition, list of facts or arbitrary philosophical speculation."
            ),
            TaskType.HOW_TO: (
                "HOW-TO RULE: Ask HOW to perform a concrete source-stated PRACTICAL operation. "
                "Respond with ordered executable steps, required prerequisites and any stated warnings. "
                "Do not confuse a philosophical proof, a chronology or an abstract classification with a user procedure. "
                "If no operational steps are explicit, do not make them up."
            ),
            TaskType.APPLICATION: (
                "APPLICATION RULE: Ask the learner to apply a source-stated principle or tool to a SPECIFIC "
                "source-attested situation/problem, naming the situation and its constraints. "
                "Answer with a justified choice, the relevant rule and the expected source-supported result. "
                "Do not merely define a tool, list its uses, or give a bare installation procedure. "
                "Never invent a case, premises, consequences or alternative solutions missing from the source."
            ),
        }.get(task, "Stay strictly within the source evidence.")

        system = f"""{language_rule}
{persona_addon}
You generate exactly one high-quality supervised instruction-response pair.
The semantic target has already been selected. Your job is wording, not inventing a new target.
Source fidelity, completeness, and standalone clarity are hard constraints.
Never mention SFT, DPO, prompts, datasets, generation, or evaluation.
"""

        evidence_block = "\n".join(f"- {ev}" for ev in target.evidence)
        plan_rows = []
        for i, step in enumerate(target.answer_plan or [], 1):
            required = "required" if bool(step.get("required", True)) else "optional"
            role = str(step.get("role") or "support")
            evidence = str(step.get("evidence") or "").strip()
            if evidence:
                # The source quote is the fact. The text below is ONLY a
                # presentation instruction, and cannot authorize new facts.
                plan_rows.append(f"{i}. [{required}] {role}: {evidence}")
                if step.get('explain'):
                    plan_rows.append(f"   Explain what matters: {str(step['explain'])[:220]}")
                if step.get('connection'):
                    plan_rows.append(f"   Connection grounded in source: {str(step['connection'])[:180]}")
        answer_plan_block = "\n".join(plan_rows) or "1. [required] core_answer: use the verified target evidence above"

        user = f"""ANCHOR CHUNK:
---
{anchor_text}
---

FULL SOURCE CONTEXT (neighbor text is supporting context only):
---
{generation_context}
---

SELECTED SEMANTIC TARGET:
- {blueprint_label}: {target.question_blueprint or "not provided; use natural source-grounded wording"}
- supervisor_visible_distinct_task_behavior: {target.task_distinction or "follow the TASK-SPECIFIC ANSWER ORGANIZATION"}
- question_register: {q_register} — {q_register_note}
- answer_register: {a_register} — {a_register_note}
- expected_source_based_claim_verdict: {(target.response_plan or {}).get('expected_verdict') or 'not applicable'}
- tested_claim_or_inferred_conclusion: {(target.response_plan or {}).get('test_claim') or (target.response_plan or {}).get('inferred_conclusion') or 'not applicable'}
- inference_bridge_if_any: {(target.response_plan or {}).get('inference_bridge') or 'not applicable'}
- {blueprint_wording_note}
- target_id: {target.target_id}
- target_summary: {target.summary}
{generation_guidance(target.difficulty_plan)}
- explicit_topic: {target.topic or "not established; do not guess"}
- dependency_type: {target.dependency_type}
- completeness: {target.completeness}
- evidence:
{evidence_block}

SOURCE-VERIFIED ANSWER COVERAGE PLAN:
{answer_plan_block}

TASK TYPE: {task.value}
TASK-SPECIFIC ANSWER ORGANIZATION: {cls._task_contract_short(task)}
{userlike_qa_guidance}
{opening_shape_guidance}
CONTENT-NEUTRAL SOURCE DISCIPLINE (source fidelity outranks formatting):
{GENRE_GUIDANCE}
- Whenever the source makes an inference, preserve the source-stated premises,
  distinctions, objections, replies, conclusions, attribution and qualifications.
- Whenever the source gives an operation, preserve executable source-backed actions,
  their order, prerequisites and verification when available. Never invent steps.
- A comparison must align the same evidenced criteria on BOTH sides, rather
  than list two descriptions; an application must resolve a concrete
  SOURCE-ATTESTED case using a SOURCE-STATED principle and its limits.
- Extraction must be compact and literal; summarization must compress the
  actual provided passage while retaining reasoning dependencies.
- Follow the QUESTION and ANSWER registers separately. Genuine diversity means
  both natural polite conversational and elegant literary Persian can appear,
  alongside modern neutral and scholarly analytical forms where suitable.
  Do not automatically mimic the source book's tone in every question/answer;
  do not force artificial literary embellishment into a technical explanation.
  Avoid repetitive exam commands (e.g. «بیان نمایید»، «تبیین کنید») and stiff
  bookish boilerplate («می‌باشد»، «می‌گردد»، «لذا») in neutral/conversational
  speech. Polite everyday spoken phrasing (e.g. «چیه؟») is ACCEPTABLE if the
  chosen register is conversational and the named topic is precise.
  Do not overuse gratuitous slang/filler («آخه»، «واسه») or require colloquial
  forms everywhere. Literary writing may be graceful but must remain faithful:
  no invented imagery or rhetorical claims. Keep source quotations unchanged.
- The answer voice and layout should fit the discipline and cognitive task;
  do not use identical introduction/conclusion templates for unrelated skills.
- Do not sacrifice any required SOURCE-VERIFIED ANSWER COVERAGE PLAN item for
  brevity, persona, aesthetics or apparent diversity. Each required source
  point needs to be explained in relation to the ACTUAL question, not merely
  named; make source-supported connections explicit in connected Persian prose.
- Avoid compressing a multi-part QA or reasoning request into one or two bare
  assertions just because the planner selected a narrow-sounding task name.
  Short answers are still correct for genuinely atomic questions/extractions.
- For claim verification, use the planned verdict only when it agrees with
  the available evidence. For inference, ensure the requested conclusion is
  DERIVED, not already quoted in the source as an explicit factual answer.
- The question should request the actual source-supported conceptual relationship
  or reasoning unit when one exists. A shallow definition question does not train
  an explanatory response; do not enlarge an isolated fact into a fabricated argument.

HARD RULES:
1. The Instruction must ask about this semantic target, not another topic from the context.
2. The target must remain anchored in the ANCHOR CHUNK; neighbor context may only complete the target.
3. Every substantive Response claim must be supported by FULL SOURCE CONTEXT.
3a. If the Question references a numbered figure/table which is absent from the
    actual training input, rewrite the question to be genuinely standalone;
    never retain an invisible visual reference.
4. If the target is an argument, objection/answer, definition chain, or enumeration, include the semantic core needed to answer it completely. Do not answer with only one premise or one list item when the question requires the whole target.
5. Do not add outside facts, invented examples, analogies, historical context, causal links, benefits, comparisons, or interpretations.
6. {standalone_rule}
6a. The question must name its specific subject/theory when referring to a numbered objection, argument, or answer. Use explicit_topic only when source-supported. For all tasks OTHER THAN summarization or faithful_rewriting never ask about «اشکال مورد بحث», «در متن», «بر اساس متن», «مثال های موجود در متن» or other unnamed passage references, in EITHER Instruction or Response. Summarization must explicitly request a summary of the supplied passage, which will be included in its training input.
6b. For a proof/argument or objection-and-reply, ask for the complete supported reasoning unit, not one isolated premise.
7. {task_rule}
8. Keep one user Instruction and one assistant Response only.
9. Instruction voice: {instruction_style}
10. Audience: {audience}
11. Response presentation preference: {fmt}. {fmt_instruction} Apply only if compatible with the LLM-selected response presentation and the source.
{constraint_text}
12. {language_rule}

{adaptive_guidance}

GROUNDED RESPONSE POLICY:
- For QA/explanation/analysis/application first answer directly; then develop the SAME target using required evidence. For extraction use a compact list; for how_to ordered actions; for comparison aligned criteria; for summarization a compressed synthesis of the supplied passage.
- When the source supports it, expand the SAME semantic target using the relevant required coverage-plan evidence above; never pad a summary or list with needless essay prose.
- Make source-supported relations explicit and readable: definitions, reasons, conditions, distinctions, sequence, objection/answer, enumeration, consequences, and conclusions may be developed only when they are present in FULL SOURCE CONTEXT.
- Required answer-plan items should normally be covered when they are relevant to the wording of the question. Optional items may be omitted.
- Paraphrase for clarity instead of copying long passages verbatim.
- Never introduce outside examples, analogies, facts, history, interpretations, causal links, or conclusions merely to make the response longer.
- Never repeat the same claim with cosmetic wording just to increase length.
- Never target a fixed word count; use the depth that covers each distinct required point clearly.
- Prefer connected, developed explanation over a terse fact dump when supported distinct points and relations warrant it.
- Form questions with enough supported conceptual scope to invite coherent explanatory depth, without inflating simple facts.
- For explanation, analysis, comparison or other multi-evidence tasks: make the
  ONE instruction ask for the relevant supported distinctions, dependencies or
  inferential relation rather than merely requesting a definition or naming a list.
- For a supported multi-part answer, explain what each required point means AND
  how the source links it to the next relevant point, in natural connected prose.
  Do not stop at a bare enumeration if the question demands an explanation.
- Treat an essential condition, qualification, position-attribution, premise,
  objection, rebuttal or restricted conclusion as a substantive part of the answer:
  fully articulate its role without strengthening or generalizing the source.
- Never merge an author’s own assertion, a quoted opposition and the author's reply or change logical conditionality.
- Compose a coherent answer, not a compressed fact dump: when useful begin with a short, substantive orientation grounded in the question; move through supported reasons or distinctions in their actual dependency order; close only when a synthesis adds information.
- An introductory sentence is NOT mandatory. Do not pad elementary definitions or enumerations.
- For arguments, maintain distinctions between what the source asserts, what it objects to, and how it replies; do not manufacture objections, proofs, causal connections or conclusions for an apparently sophisticated answer.
- Do not substitute decorative headings, forced premise/objection sections, or a table for a genuine explanation.

{("PREVIOUS ATTEMPT FAILED QUALITY CONTROL (fix this specifically): " + repair_feedback) if repair_feedback else ""}
Before answering, silently verify that every answer claim is traceable to the source, that required coverage has not been omitted, and that the question can be understood without hidden context.

Return exactly:
Instruction: [one question]
Response: [one complete grounded answer]

Return nothing else."""
        return cls._format_prompt(system, user)

    @staticmethod
    def _task_contract_short(task: TaskType) -> str:
        return {
            TaskType.GROUNDED_QA: "One natural standalone source-answerable question, explained fluently; not a disguised transformation or comparison.",
            TaskType.ARGUMENT_RECONSTRUCTION: "Request and reconstruct attested premises, qualifiers and conclusion; preserve objection/reply and attribution.",
            TaskType.COMPARATIVE_ANALYSIS: "Name both attested sides; compare on parallel evidenced criteria.",
            TaskType.FAITHFUL_REWRITING: "Request a faithful fluent rewrite of the PROVIDED PASSAGE; preserve all meaning and logic without summary.",
            TaskType.STRUCTURED_EXTRACTION: "Request a checkable structured extraction of explicit items and relations.",
            TaskType.CLAIM_VERIFICATION: "Give a test proposition and request supported/contradicted/not-established verdict with evidence.",
            TaskType.GROUNDED_INFERENCE: "Infer only an evidence-warranted consequence from stated premises and conditions.",
            TaskType.GROUNDED_COMPOSITION: "Compose fluent coherent Persian exposition connecting multiple distinct supported ideas.",
            TaskType.SUMMARIZATION: "Explicitly ask to summarize the provided passage; provide a shorter synthesis retaining crucial arguments.",
            TaskType.COMPARISON: "Name two source-supported alternatives; compare their corresponding criteria.",
            TaskType.ANALYSIS: "Ask for the source's reasoning and reconstruct premises, objection/reply and conclusion faithfully.",
            TaskType.HOW_TO: "Ask how to perform an explicit practical operation; give ordered actionable source-backed steps.",
            TaskType.APPLICATION: "Apply a source-stated rule to a source-attested case; state a justified decision and result.",
            TaskType.EXTRACTION: "Ask to extract explicitly listed facts; enumerate them without commentary.",
            TaskType.EXPLANATION: "Explain concept and supported reasons or relations, not just a list.",
            TaskType.QA: "Answer one direct source-anchored question clearly and fully.",
        }.get(task, "Preserve source meaning and answer fully.")

    @classmethod
    def build_repair(
        cls,
        task: TaskType,
        text: str,
        n_pairs: int,
        output_language: str,
    ) -> str:
        """Strict retry prompt used after wrong-language or unparsable output."""
        language_rule = output_language_rule(text, output_language)
        system = (
            "You are a strict source-grounded question-answer assistant. "
            f"{language_rule} "
            "Return only the requested pairs with no preamble, headings, "
            "analysis, markdown fences, or meta-commentary."
        )
        user = f"""Source text:
---
{text[:6800]}
---

Generate exactly {n_pairs} {task.value} instruction-response pairs grounded only in the source.
TASK CONTRACT: {cls._task_contract_short(task)}

Mandatory rules:
- {language_rule}
- Do not discuss SFT, DPO, data generation, prompts, or the generation process
- Do not add information absent from the source
- Start the first line with Instruction:
- Put Response: immediately after each instruction

Exact repeated format:
Instruction: [question]
Response: [answer]

Return exactly {n_pairs} pairs."""
        return cls._format_prompt(system, user)

    @classmethod
    def _explanation(cls, text: str, n: int) -> str:
        system = "You are an expert educator creating training data for an AI assistant."
        user = f"""Given this text:

---
{text[:6800]}
---

Generate {n} instruction-response pairs where the user asks for EXPLANATION of concepts.

Requirements:
- {output_language_rule(text)}
- Instructions sound like a student asking a teacher
- Responses explain clearly using ONLY information from the text
- Cover different concepts
- Generate in the same language as the provided text. If the text is Persian, generate Persian Instruction and Persian Response. Keep labels exactly Instruction: and Response:

Format exactly:
Instruction: [question asking "explain X" or "what is Y" or "how does Z work"]
Response: [clear explanation]

Generate {n} pairs."""
        return cls._format_prompt(system, user)

    @classmethod
    def _qa(cls, text: str, n: int) -> str:
        system = "You are an expert creating question-answer training data."
        user = f"""Given this text:

---
{text[:6800]}
---

Generate {n} realistic question-answer pairs.

Requirements:
- {output_language_rule(text)}
- Questions specific and answerable from the text
- Include factual, conceptual, and "why" questions
- Answers accurate and complete
- If text lacks info, say so in response

Format exactly:
Instruction: [specific question]
Response: [accurate answer from text]

Generate {n} pairs."""
        return cls._format_prompt(system, user)

    @classmethod
    def _summarization(cls, text: str, n: int) -> str:
        system = "You are an expert creating summarization training data."
        user = f"""Given this text:

---
{text[:6800]}
---

Generate {n} summarization tasks.

Requirements:
- {output_language_rule(text)}
- Ask for different summary types (brief, detailed, key points, main argument)
- Summaries capture essence without losing critical info
- Based ONLY on provided text

Format exactly:
Instruction: [summarize X / what are main points / briefly explain Y]
Response: [summary from text]

Generate {n} pairs."""
        return cls._format_prompt(system, user)

    @classmethod
    def _comparison(cls, text: str, n: int) -> str:
        system = "You are an expert creating comparison training data."
        user = f"""Given this text:

---
{text[:6800]}
---

Generate {n} comparison or contrast tasks.

Requirements:
- {output_language_rule(text)}
- Identify concepts that can be compared within the text
- Ask for similarities, differences, or pros/cons
- Response references specific parts of text

Format exactly:
Instruction: [compare X and Y / difference between A and B]
Response: [comparison based on text]

Generate {n} pairs."""
        return cls._format_prompt(system, user)

    @classmethod
    def _how_to(cls, text: str, n: int) -> str:
        system = "You are an expert creating procedural training data."
        user = f"""Given this text:

---
{text[:6800]}
---

Generate {n} procedural/how-to instruction pairs.

Requirements:
- {output_language_rule(text)}
- Identify steps, methods, or procedures described
- Instructions ask "how do I..." or "what are the steps..."
- Responses step-by-step and actionable
- Include prerequisites or warnings from text

Format exactly:
Instruction: [how to do X / steps for Y / guide me through Z]
Response: [step-by-step guide from text]

Generate {n} pairs."""
        return cls._format_prompt(system, user)

    @classmethod
    def _analysis(cls, text: str, n: int) -> str:
        system = "You are an expert creating analytical training data."
        user = f"""Given this text:

---
{text[:6800]}
---

Generate {n} analysis tasks.

Requirements:
- {output_language_rule(text)}
- Ask for interpretation of data, trends, or arguments
- Require reasoning beyond mere facts
- Responses analyze using ONLY text information

Format exactly:
Instruction: [analyze X / what does Y imply / interpret Z]
Response: [analysis from text]

Generate {n} pairs."""
        return cls._format_prompt(system, user)

    @classmethod
    def _extraction(cls, text: str, n: int) -> str:
        system = "You are an expert creating information extraction training data."
        user = f"""Given this text:

---
{text[:6800]}
---

Generate {n} extraction tasks.

Requirements:
- {output_language_rule(text)}
- Ask to extract specific information (names, dates, numbers, facts)
- Responses list extracted info accurately
- Only extract what exists in text

Format exactly:
Instruction: [extract X / list all Y / find Z in text]
Response: [extracted information from text]

Generate {n} pairs."""
        return cls._format_prompt(system, user)

    @classmethod
    def _application(cls, text: str, n: int) -> str:
        system = "You are an expert creating application-based training data."
        user = f"""Given this text:

---
{text[:6800]}
---

Generate {n} application tasks.

Requirements:
- {output_language_rule(text)}
- Ask how to apply concepts in realistic scenarios
- Responses use text knowledge in practical context
- Scenarios should be grounded in text

Format exactly:
Instruction: [how would you apply X / in scenario Y, what happens / use Z to solve W]
Response: [application based on text]

Generate {n} pairs."""
        return cls._format_prompt(system, user)

    @classmethod
    def _rewrite(cls, text: str, n: int) -> str:
        system = "You are an expert creating rewrite/refine training data."
        user = f"""Given this text:

---
{text[:6800]}
---

Generate {n} rewrite tasks.

Requirements:
- {output_language_rule(text)}
- Ask to rewrite text for different audience, tone, or format
- Responses maintain meaning while changing style
- Only use information from original text

Format exactly:
Instruction: [rewrite X for beginners / make Y more formal / simplify Z]
Response: [rewritten version based on text]

Generate {n} pairs."""
        return cls._format_prompt(system, user)


class OutputParser:
    """Parses raw model output into InstructionPair objects."""

    @staticmethod
    def _normalize_labels(text: str) -> str:
        """Accept English/Persian labels while keeping one internal format."""
        normalized = text or ""
        instruction_pattern = (
            r"(?im)(?:\*\*)?\s*"
            r"(?:Instruction|پرسش|س[ؤو]ال|دستور(?:العمل)?)"
            r"\s*[:：]\s*(?:\*\*)?"
        )
        response_pattern = (
            r"(?im)(?:\*\*)?\s*"
            r"(?:Response|پاسخ|جواب)"
            r"\s*[:：]\s*(?:\*\*)?"
        )
        normalized = re.sub(instruction_pattern, "\nInstruction: ", normalized)
        normalized = re.sub(response_pattern, "\nResponse: ", normalized)
        return normalized

    @staticmethod
    def _json_pairs(text: str) -> List[Tuple[str, str]]:
        """Best-effort fallback for models that return JSON despite the prompt."""
        stripped = (text or "").strip()
        candidates = [stripped]
        start, end = stripped.find("{"), stripped.rfind("}")
        if start >= 0 and end > start:
            candidates.append(stripped[start:end + 1])
        start, end = stripped.find("["), stripped.rfind("]")
        if start >= 0 and end > start:
            candidates.append(stripped[start:end + 1])

        parsed: Any = None
        for candidate in candidates:
            try:
                parsed = json.loads(candidate)
                break
            except Exception:
                continue

        if parsed is None:
            return []
        if isinstance(parsed, dict):
            parsed = parsed.get("pairs", parsed.get("items", [parsed]))
        if not isinstance(parsed, list):
            return []

        output: List[Tuple[str, str]] = []
        for item in parsed:
            if not isinstance(item, dict):
                continue
            instruction = (
                item.get("instruction")
                or item.get("question")
                or item.get("پرسش")
                or item.get("سؤال")
                or ""
            )
            response = (
                item.get("response")
                or item.get("answer")
                or item.get("پاسخ")
                or ""
            )
            if str(instruction).strip() and str(response).strip():
                output.append((str(instruction).strip(), str(response).strip()))
        return output

    @staticmethod
    def parse(
        text: str,
        chunk_id: str,
        task_type: TaskType,
        source_text: str = "",
        model_name: str = "gemma-4-31b-it",
    ) -> List[InstructionPair]:
        pairs = []
        normalized_text = OutputParser._normalize_labels(text)

        # Split by Instruction:
        segments = re.split(
            r"(?im)(?:^|\n)\s*(?:\d+[\.\)]\s*)?Instruction:\s*",
            normalized_text,
        )

        pair_index = 0
        for segment in segments[1:]:  # Skip first (before first Instruction:)
            segment = segment.strip()
            if not segment or not re.search(r"(?im)(?:^|\n)\s*Response:\s*", segment):
                continue

            parts = re.split(
                r"(?im)(?:^|\n)\s*Response:\s*",
                segment,
                maxsplit=1,
            )
            if len(parts) != 2:
                continue

            instruction = parts[0].strip()
            response = parts[1].strip()

            # Remove trailing artifacts (next pair indicator, etc.)
            response = re.split(r'(?:Instruction:|#{3,}|_{3,})', response, maxsplit=1)[0].strip()

            # Clean up numbering
            instruction = re.sub(r'^\d+[\.\)]\s*', '', instruction)
            response = re.sub(r'^\d+[\.\)]\s*', '', response)

            # Skip if too short
            if len(instruction.split()) < 3 or len(response.split()) < 8:
                continue

            pair_id = hashlib.md5(f"{chunk_id}_{task_type.value}_{pair_index}_{instruction[:50]}".encode()).hexdigest()[:16]

            pairs.append(InstructionPair(
                pair_id=pair_id,
                source_chunk_id=chunk_id,
                task_type=task_type.value,
                instruction=instruction,
                response=response,
                source_text=source_text,        # ← ADD THIS LINE
                model_name=model_name,
                metadata={"parse_index": pair_index, "task": task_type.value}
            ))
            pair_index += 1

        if not pairs:
            for instruction, response in OutputParser._json_pairs(text):
                if len(instruction.split()) < 3 or len(response.split()) < 8:
                    continue
                pair_id = hashlib.md5(
                    f"{chunk_id}_{task_type.value}_{pair_index}_{instruction[:50]}".encode()
                ).hexdigest()[:16]
                pairs.append(InstructionPair(
                    pair_id=pair_id,
                    source_chunk_id=chunk_id,
                    task_type=task_type.value,
                    instruction=instruction,
                    response=response,
                    source_text=source_text,
                    model_name=model_name,
                    metadata={"parse_index": pair_index, "task": task_type.value},
                ))
                pair_index += 1

        return pairs


class PairValidator:
    """Validates generated pairs before output."""

    def __init__(
        self,
        min_instruction_words: int = 3,
        min_response_words: int = 8,
        max_response_words: int = 800
    ):
        self.min_instruction_words = min_instruction_words
        self.min_response_words = min_response_words
        self.max_response_words = max_response_words
        self.seen_instructions: set = set()
        self.last_reason: str = ""
        self.last_batch_diagnostics: List[Dict[str, Any]] = []

    def validate_with_reason(
        self,
        pair: InstructionPair,
        source_text: str = "",
        expected_language: Optional[str] = None,
        *, check_duplicate: bool = True,
    ) -> Tuple[bool, str]:
        # Length checks
        inst_words = len(pair.instruction.split())
        resp_words = len(pair.response.split())

        if inst_words < self.min_instruction_words:
            return False, "instruction_too_short"
        if resp_words < self.min_response_words:
            return False, "response_too_short"
        if resp_words > self.max_response_words:
            return False, "response_too_long"

        pair_text = f"{pair.instruction}\n{pair.response}"
        pair_persian_ratio = persian_ratio(pair_text)
        if expected_language == "fa" and pair_persian_ratio < 0.35:
            return False, "wrong_output_language_expected_fa"
        if expected_language == "en" and pair_persian_ratio >= 0.50:
            return False, "wrong_output_language_expected_en"

        # Cheap hard guards before the LLM quality judge. These catch the exact
        # failure modes seen in the current dataset without banning legitimate
        # surface diversity.
        meta_re = re.compile(
            r"(?:\bSFT\b|\bDPO\b|training\s*data|data\s*generation|"
            r"داده[‌\s-]*آموزشی|تولید\s*داده|پرامپت|prompt)",
            re.IGNORECASE,
        )
        if meta_re.search(pair_text):
            return False, "meta_contamination"

        if pair.metadata.get("standalone_sft"):
            target_topic = str((pair.metadata.get("semantic_target") or {}).get("topic") or "")
            dependency_type = str((pair.metadata.get("semantic_target") or {}).get("dependency_type") or "")
            quality_problem = standalone_problem(pair.instruction, pair.response, target_topic, dependency_type)
            if quality_problem:
                return False, quality_problem
            # The PDF's numbered figures and tables are not present in an
            # ordinary standalone SFT user message. Reject before the LLM judge
            # instead of accepting an unanswerable but well-written question.
            if missing_visual_reference(pair.instruction):
                return False, "missing_figure_or_table_in_training_input"

        if os.getenv("SFT_TASK_FIDELITY_GUARD", "1") != "0":
            fidelity_error = task_fidelity_problem(pair.task_type, pair.instruction, pair.response, source_text)
            if fidelity_error:
                return False, fidelity_error

        if pair.task_type == TaskType.EXTRACTION.value:
            analogy_re = re.compile(r"(?:مانند|مثل|همچون|گویی|به\s*سان|for\s+example|for\s+instance|like\s+a)", re.IGNORECASE)
            response_has_analogy = bool(analogy_re.search(pair.response))
            source_has_analogy = bool(analogy_re.search(source_text or ""))
            if response_has_analogy and not source_has_analogy:
                return False, "unnecessary_external_example"

        if re.search(r"(?m)^\s*#\S+", pair.response):
            return False, "hashtag_format_leakage"

        if re.search(r"(?:رو\s*\(روی\s*کارت\)|پشت\s*\(پاسخ|front\s*:|back\s*:)", pair.response, re.IGNORECASE):
            return False, "flashcard_label_leakage"

        source_has_code = bool(re.search(r"```|\bdef\s+\w+\s*\(|\bclass\s+\w+|\bimport\s+\w+", source_text or "", re.IGNORECASE))
        response_has_code = bool(re.search(r"```|\bdef\s+\w+\s*\(|\bclass\s+\w+|\bimport\s+\w+", pair.response, re.IGNORECASE))
        if response_has_code and not source_has_code:
            return False, "code_not_supported_by_source"

        # Single-turn SFT must not contain a self-authored multi-turn transcript.
        role_labels = re.findall(
            r"(?m)^\s*(?:استاد|دانشجو|کارآموز|خبرنگار|کارشناس|پرسشگر|پاسخ(?:دهنده)?|user|assistant)\s*:",
            pair.response,
            re.IGNORECASE,
        )
        if len(role_labels) >= 2:
            return False, "multi_turn_transcript_in_single_response"

        # Deduplication (exact match on normalized instruction)
        normalized = re.sub(r'[^\w\s]', '', pair.instruction.lower()).strip()
        if check_duplicate and normalized in self.seen_instructions:
            return False, "duplicate_instruction"

        # Basic groundedness: response should share some content with source.
        # Generation is required to stay in the source language; therefore a
        # small lexical-overlap floor remains a useful hallucination check.
        if source_text:
            resp_words_set = set(
                re.findall(
                    r"[A-Za-z]+|[\u0600-\u06FF]+|[0-9۰-۹]+",
                    pair.response.lower(),
                )[:50]
            )
            source_words_set = set(re.findall(r"[A-Za-z]+|[\u0600-\u06FF]+|[0-9۰-۹]+", source_text.lower()))
            overlap = len(resp_words_set & source_words_set) / max(len(resp_words_set), 1)
            min_overlap = 0.03 if looks_persian(source_text) else 0.08
            if overlap < min_overlap:
                return False, f"low_source_overlap:{overlap:.3f}<{min_overlap:.3f}"

        # Mark as seen only after all checks pass. Previously, rejected pairs
        # poisoned retries by remaining in the deduplication set.
        if check_duplicate:
            self.seen_instructions.add(normalized)
        return True, "accepted"

    def release_instruction(self, pair: InstructionPair) -> None:
        """A failed quality candidate must not poison its own retry."""
        normalized = re.sub(r'[^\w\s]', '', pair.instruction.lower()).strip()
        self.seen_instructions.discard(normalized)

    def validate(
        self,
        pair: InstructionPair,
        source_text: str = "",
        expected_language: Optional[str] = None,
    ) -> bool:
        accepted, reason = self.validate_with_reason(
            pair,
            source_text,
            expected_language,
        )
        self.last_reason = reason
        return accepted

    def validate_batch(
        self,
        pairs: List[InstructionPair],
        source_text: str = "",
        expected_language: Optional[str] = None,
    ) -> List[InstructionPair]:
        valid = []
        self.last_batch_diagnostics = []
        for index, pair in enumerate(pairs):
            accepted, reason = self.validate_with_reason(
                pair,
                source_text,
                expected_language,
            )
            self.last_batch_diagnostics.append({
                "pair_index": index,
                "accepted": accepted,
                "reason": reason,
                "instruction_words": len(pair.instruction.split()),
                "response_words": len(pair.response.split()),
                "persian_ratio": round(
                    persian_ratio(f"{pair.instruction}\n{pair.response}"),
                    4,
                ),
            })
            if accepted:
                valid.append(pair)
        return valid


class InstructionGenerator:
    """Generate source-grounded SFT pairs from an anchor chunk plus support context."""

    def __init__(
        self,
        model_wrapper=None,
        task_selector: Optional[TaskSelector] = None,
        prompt_builder: Optional[PromptBuilder] = None,
        parser: Optional[OutputParser] = None,
        validator: Optional[PairValidator] = None,
        diversity_engine: Optional[AttributeInjector] = None,
        target_planner: Optional[SemanticTargetPlanner] = None,
        num_variations_per_task: int = 1,
        forced_tasks: Optional[list] = None,
        default_temp: Optional[float] = None,
        max_tokens: int = 2200,
        source_language: str = "auto",
        target_language: str = "fa",
        max_generation_attempts: int = 2,
        enable_target_planner: bool = True,
        max_semantic_targets: int = 4,
        planner_max_tokens: int = 1200,
        target_generation_concurrency: int = 4,
        progress_callback: Optional[Any] = None,
        adaptive_response_planner: Optional[AdaptiveResponsePlanner] = None,
    ):
        self.model = model_wrapper
        self.task_selector = task_selector or TaskSelector()
        self.prompt_builder = prompt_builder or PromptBuilder()
        self.adaptive_response_planner = adaptive_response_planner or AdaptiveResponsePlanner()
        self.parser = parser or OutputParser()
        self.validator = validator or PairValidator()
        self.diversity_engine = diversity_engine or AttributeInjector()
        self.target_planner = target_planner or SemanticTargetPlanner()
        self.num_variations_per_task = max(1, int(num_variations_per_task))
        self.forced_tasks = forced_tasks
        self.default_temp = default_temp
        self.max_tokens = max_tokens
        self.source_language = source_language
        self.target_language = target_language
        self.max_generation_attempts = max(1, int(max_generation_attempts))
        self.enable_target_planner = bool(enable_target_planner)
        self.max_semantic_targets = max(2, int(max_semantic_targets))
        self.planner_max_tokens = max(256, int(planner_max_tokens))
        self.target_generation_concurrency = max(1, int(target_generation_concurrency))
        self.generation_language = "auto"
        self.last_diagnostics: List[Dict[str, Any]] = []
        self.last_timings: Dict[str, Any] = {}
        self.last_metrics: Dict[str, Any] = {}
        self.last_progress: Dict[str, Any] = {}
        self.progress_callback = progress_callback

    @staticmethod
    def _elapsed(start_time: float) -> float:
        return round(time.perf_counter() - start_time, 6)

    def _add_time(self, key: str, seconds: float) -> None:
        self.last_timings[key] = round(float(self.last_timings.get(key, 0.0)) + float(seconds), 6)

    def _inc_metric(self, key: str, value: int = 1) -> None:
        self.last_metrics[key] = int(self.last_metrics.get(key, 0)) + int(value)

    def _set_progress(
        self,
        *,
        stage: str,
        completed: int,
        total: int,
        started_at: float,
        extra: Optional[Dict[str, Any]] = None,
    ) -> None:
        total = max(int(total), 0)
        completed = max(int(completed), 0)
        percent = 100.0 if total == 0 else min(100.0, (completed / total) * 100.0)
        elapsed = self._elapsed(started_at)
        rate = (completed / elapsed) if elapsed > 0 and completed > 0 else 0.0
        remaining = max(total - completed, 0)
        eta = (remaining / rate) if rate > 0 else None
        payload: Dict[str, Any] = {
            "stage": stage,
            "completed": completed,
            "total": total,
            "percent": round(percent, 2),
            "elapsed_sec": elapsed,
            "eta_sec": round(eta, 3) if eta is not None else None,
        }
        if extra:
            payload.update(extra)
        self.last_progress = payload
        if self.progress_callback is not None:
            try:
                self.progress_callback({
                    "progress": dict(self.last_progress),
                    "timings": dict(self.last_timings),
                    "metrics": dict(self.last_metrics),
                })
            except Exception:
                # Telemetry must never change generation behavior.
                pass

    def _select_tasks(self, assessment: AssessmentResult, content_profile: Any) -> List[TaskType]:
        if self.forced_tasks:
            tasks: List[TaskType] = []
            for value in self.forced_tasks:
                try:
                    task = TaskType(value)
                except ValueError:
                    continue
                if content_profile.task_score(task) >= self.task_selector.TASK_THRESHOLD:
                    tasks.append(task)
            if tasks:
                return tasks[: self.task_selector.MAX_TASKS]
        return self.task_selector.select(assessment, content_profile)

    @staticmethod
    def _assign_targets_to_tasks(
        targets: List[SemanticTarget],
        tasks: List[TaskType],
    ) -> List[Tuple[SemanticTarget, TaskType]]:
        if not targets or not tasks:
            return []
        usage = {task.value: 0 for task in tasks}
        allowed = {task.value: task for task in tasks}
        assignments: List[Tuple[SemanticTarget, TaskType]] = []
        for target in targets:
            roles = {str(step.get("role", "")) for step in (target.answer_plan or [])}
            dependency = target.dependency_type
            evidence_text = " ".join(target.evidence)

            def supported_by_plan(task: TaskType) -> bool:
                """Specific skills need positive source-verified planning evidence."""
                if task == TaskType.HOW_TO:
                    return "sequence" in roles and bool(re.search(
                        r"(?:نصب|کلیک|فشار\s*دهید|انتخاب\s*کنید|وارد\s*کنید|ذخیره\s*کنید|اجرا\s*کنید|باز\s*کنید|بسازید|"
                        r"وصل\s*کنید|متصل\s*کنید|تنظیم\s*کنید|راه\s*انداز|"
                        r"install|click|configure|step|first|then)", evidence_text, re.IGNORECASE))
                if task == TaskType.APPLICATION:
                    return ("example" in roles and bool(roles & {"condition", "consequence", "core_answer"})) or (
                        bool(roles & {"condition", "consequence"}) and
                        bool(re.search(r"(?:کاربرد|استفاده|در\s*عمل|برای\s*حل|برای\s*انجام|"
                                       r"به\s*کار|apply|use\s+case|in\s+practice)", evidence_text, re.IGNORECASE))
                    )
                if task == TaskType.COMPARISON:
                    return "contrast" in roles or dependency == "comparison_chain" or (
                        "distinction" in roles and len(target.evidence) >= 2)
                if task == TaskType.ANALYSIS:
                    return dependency in {"argument_chain", "objection_answer"} or (
                        bool(roles & {"reason", "objection", "condition"}) and
                        bool(roles & {"conclusion", "answer", "consequence"}))
                if task == TaskType.SUMMARIZATION:
                    return len(target.evidence) >= 2
                return True

            candidates = [allowed[name] for name in target.recommended_tasks
                          if name in allowed and supported_by_plan(allowed[name])]
            if not candidates:
                # Don't silently turn an unsupported application into a made-up
                # scenario or a proof into a procedure. Fall back only to a
                # general source-compatible task; otherwise omit the target.
                candidates = [task for task in tasks if task in {TaskType.QA, TaskType.EXPLANATION, TaskType.EXTRACTION}]
                if not candidates:
                    continue
            def fit(task: TaskType) -> float:
                # Only source-verified planner roles increase specificity.
                if task == TaskType.HOW_TO and "sequence" in roles:
                    return 4.0
                if task == TaskType.COMPARISON and ("contrast" in roles or dependency == "comparison_chain"):
                    return 4.0
                if task == TaskType.ANALYSIS and (dependency in {"argument_chain", "objection_answer"} or {"reason", "conclusion"} <= roles):
                    return 4.0
                if task == TaskType.APPLICATION and ("example" in roles and ("consequence" in roles or "condition" in roles)):
                    return 4.0
                if task == TaskType.EXTRACTION and "enumeration_item" in roles:
                    return 2.0
                if task == TaskType.SUMMARIZATION and len(target.evidence) >= 2:
                    return 1.5
                if task == TaskType.EXPLANATION and ("definition" in roles or "reason" in roles):
                    return 1.0
                return 0.0
            # A high-fit grounded task beats generic QA, but repeated use across
            # independent targets is modestly discouraged. Never force a task
            # missing from the planner's recommended-and-allowed intersection.
            candidates.sort(key=lambda task: (-(fit(task) - 0.8 * usage[task.value]), tasks.index(task)))
            chosen = candidates[0]
            usage[chosen.value] += 1
            assignments.append((target, chosen))
        return assignments

    def _generation_temperature(self, attempt: int) -> float:
        if attempt > 1:
            return 0.1
        if self.default_temp is not None:
            return float(self.default_temp)
        if self.num_variations_per_task > 1:
            return random.choice([0.35, 0.45, 0.55])
        return 0.45

    def _attach_pair_metadata(
        self,
        pair: InstructionPair,
        *,
        attrs: Dict[str, Any],
        content_profile: Any,
        target: Optional[SemanticTarget],
        context_metadata: Dict[str, Any],
        anchor_text: str,
        standalone_sft: bool,
    ) -> None:
        passage_task = pair.task_type in {TaskType.SUMMARIZATION.value, TaskType.FAITHFUL_REWRITING.value}
        pair.metadata["standalone_sft"] = bool(standalone_sft and not passage_task)
        pair.metadata["task_input_mode"] = "source_passage" if passage_task else "standalone"
        pair.metadata["anchor_text_chars"] = len(anchor_text or "")
        pair.metadata["context_assembly"] = dict(context_metadata or {})
        pair.metadata["source_evidence"] = {
            "anchor_chunk_id": pair.source_chunk_id,
            "anchor_text": anchor_text,
            "full_generation_context": pair.source_text,
            "source_sha256": source_fingerprint(pair.source_text),
            "context_assembly": dict(context_metadata or {}),
        }
        pair.metadata["diversity_attrs"] = {
            "persona": getattr(attrs.get("persona"), "name", "default"),
            "audience": attrs.get("audience", "general"),
            "format": attrs.get("format", "standard_qa"),
            "constraints": [getattr(c, "name", str(c)) for c in (attrs.get("constraints", []) or [])],
            "combo_key": attrs.get("combo_key", ""),
        }
        pair.metadata["content_profile"] = {
            "content_type": content_profile.content_type,
            "task_support": content_profile.task_support,
            "signals": content_profile.signals,
            "training_value": content_profile.training_value,
            "risk_flags": content_profile.risk_flags,
            "notes": content_profile.notes,
        }
        if target is not None:
            if target.response_plan and target.response_plan.get("provenance") == "unified_llm":
                pair.metadata["unified_task_plan"] = {
                    "task": pair.task_type,
                    "question_blueprint": target.question_blueprint,
                    "task_distinction": target.task_distinction,
                    "style": dict(target.response_plan),
                    "planner_mode": "unified_v1",
                }
            pair.metadata["semantic_target"] = target.to_dict()
            if target.difficulty_plan:
                pair.metadata["difficulty_plan"] = dict(target.difficulty_plan)
            pair.metadata["target_id"] = target.target_id
            pair.metadata["evidence"] = list(target.evidence)
            pair.metadata["answer_plan"] = [dict(x) for x in (target.answer_plan or [])]
            try:
                task_enum = TaskType(pair.task_type)
            except Exception:
                task_enum = TaskType.QA
            pair.metadata["answer_depth_policy"] = "LLM adaptive response planning; no word-count target"

    def _generate_fallback_by_task(
        self,
        chunk: DocumentChunk,
        assessment: AssessmentResult,
        tasks: List[TaskType],
        content_profile: Any,
        anchor_text: str,
        generation_context: str,
        context_metadata: Dict[str, Any],
        standalone_sft: bool,
        generation_config: Dict[str, Any],
    ) -> List[InstructionPair]:
        """Compatibility fallback when target planning fails.

        It deliberately generates one pair per compatible task at low temperature;
        the downstream evaluator and semantic selector remain the safety net.
        Telemetry is additive and does not change generation semantics.
        """
        fallback_wall_start = time.perf_counter()
        output: List[InstructionPair] = []
        total_tasks = len(tasks)
        self.last_metrics["fallback_tasks_total"] = total_tasks
        self.last_metrics["fallback_tasks_completed"] = 0

        for task_index, task in enumerate(tasks, start=1):
            step_start = time.perf_counter()
            attrs = self.diversity_engine.sample_attributes(
                f"{chunk.chunk_id}_{task.value}_fallback",
                profile=content_profile,
                task=task,
            )
            self._add_time("diversity_sampling_sum_sec", self._elapsed(step_start))

            accepted_for_task = False
            for attempt in range(1, self.max_generation_attempts + 1):
                attempt_start = time.perf_counter()
                self._inc_metric("generation_attempts")
                if attempt > 1:
                    self._inc_metric("retry_count")

                step_start = time.perf_counter()
                prompt = self.prompt_builder.build(
                    task,
                    generation_context,
                    n_pairs=1,
                    attributes=attrs,
                    output_language=self.generation_language,
                ) if attempt == 1 else self.prompt_builder.build_repair(
                    task,
                    generation_context,
                    n_pairs=1,
                    output_language=self.generation_language,
                )
                prompt_sec = self._elapsed(step_start)
                self._add_time("prompt_build_sum_sec", prompt_sec)

                temp = self._generation_temperature(attempt)
                step_start = time.perf_counter()
                raw = self.model.generate(prompt, temperature=temp, max_tokens=self.max_tokens) if self.model else self._mock_generate(task, self.generation_language)
                llm_sec = self._elapsed(step_start)
                self._add_time("llm_generation_sum_sec", llm_sec)
                self._inc_metric("llm_calls")

                step_start = time.perf_counter()
                pairs = self.parser.parse(
                    raw,
                    chunk_id=chunk.chunk_id,
                    task_type=task,
                    source_text=generation_context,
                )
                parse_sec = self._elapsed(step_start)
                self._add_time("parse_sum_sec", parse_sec)
                self._inc_metric("parsed_pairs", len(pairs))

                step_start = time.perf_counter()
                for pair in pairs:
                    self._attach_pair_metadata(
                        pair,
                        attrs=attrs,
                        content_profile=content_profile,
                        target=None,
                        context_metadata=context_metadata,
                        anchor_text=anchor_text,
                        standalone_sft=standalone_sft,
                    )
                metadata_sec = self._elapsed(step_start)
                self._add_time("metadata_attach_sum_sec", metadata_sec)

                step_start = time.perf_counter()
                valid = self.validator.validate_batch(
                    pairs,
                    generation_context,
                    expected_language=self.generation_language,
                )
                validation_sec = self._elapsed(step_start)
                self._add_time("validation_sum_sec", validation_sec)
                self._inc_metric("valid_pairs", len(valid))

                attempt_total_sec = self._elapsed(attempt_start)
                self.last_diagnostics.append({
                    "stage": "fallback_generation",
                    "task_type": task.value,
                    "attempt": attempt,
                    "temperature": temp,
                    "parsed_pairs": len(pairs),
                    "valid_pairs": len(valid),
                    "timings": {
                        "prompt_build_sec": prompt_sec,
                        "llm_call_sec": llm_sec,
                        "parse_sec": parse_sec,
                        "metadata_attach_sec": metadata_sec,
                        "validation_sec": validation_sec,
                        "attempt_total_sec": attempt_total_sec,
                    },
                    "validation": list(self.validator.last_batch_diagnostics),
                    "raw_preview": raw[:500],
                })
                if valid and self.model and os.getenv("SFT_RESPONSE_QUALITY_GATE", "1").strip().lower() not in ("0", "false", "off"):
                    checked_pairs = []
                    for candidate in valid:
                        verified, quality = assess_and_revise(
                            self.model, candidate, source=generation_context,
                            required_steps=[], task=task.value, validator=self.validator,
                            expected_language=self.generation_language,
                            max_tokens=int(os.getenv("SFT_RESPONSE_REVISE_MAX_TOKENS", "4096")),
                        )
                        self.last_diagnostics[-1].setdefault("response_quality", []).append(quality)
                        if verified is not None:
                            verified.metadata["response_quality_gate"] = quality
                            checked_pairs.append(verified)
                        else:
                            self.validator.release_instruction(candidate)
                    valid = checked_pairs
                if valid:
                    pair = valid[0]
                    pair.generation_config = {
                        **generation_config,
                        "task_type": task.value,
                        "prompt_length": len(prompt),
                        "temperature": temp,
                        "attempt": attempt,
                        "target_planner_fallback": True,
                    }
                    output.append(pair)
                    accepted_for_task = True
                    break

            self.last_metrics["fallback_tasks_completed"] = task_index
            if accepted_for_task:
                self._inc_metric("fallback_tasks_succeeded")
            self._set_progress(
                stage="fallback_generation",
                completed=task_index,
                total=total_tasks,
                started_at=fallback_wall_start,
                extra={"task_type": task.value},
            )

        self.last_timings["fallback_generation_wall_sec"] = self._elapsed(fallback_wall_start)
        return output

    def generate(
        self,
        chunk: DocumentChunk,
        assessment: AssessmentResult,
        anchor_text: Optional[str] = None,
        generation_context: Optional[str] = None,
        context_metadata: Optional[Dict[str, Any]] = None,
        standalone_sft: bool = True,
    ) -> List[InstructionPair]:
        """Generate instruction pairs for one anchor chunk with detailed telemetry.

        `chunk.content` remains the assessed anchor by default. `generation_context`
        may contain bounded previous/next context supplied by the orchestrator.
        Semantic target planning prevents those neighbors from becoming unrelated
        training targets. Timing collection is observational only.
        """
        total_start = time.perf_counter()
        self.last_diagnostics = []
        self.last_timings = {
            "content_profile_sec": 0.0,
            "task_selection_sec": 0.0,
            "semantic_target_planner_sec": 0.0,
            "target_task_assignment_sec": 0.0,
            "diversity_sampling_sum_sec": 0.0,
            "prompt_build_sum_sec": 0.0,
            "llm_generation_sum_sec": 0.0,
            "parse_sum_sec": 0.0,
            "metadata_attach_sum_sec": 0.0,
            "validation_sum_sec": 0.0,
            "semantic_dedup_sec": 0.0,
        }
        self.last_metrics = {
            "chunk_id": chunk.chunk_id,
            "generation_attempts": 0,
            "llm_calls": 0,
            "retry_count": 0,
            "parsed_pairs": 0,
            "valid_pairs": 0,
            "output_pairs": 0,
        }
        self.last_progress = {
            "stage": "initializing",
            "completed": 0,
            "total": 0,
            "percent": 0.0,
            "elapsed_sec": 0.0,
            "eta_sec": None,
        }

        step_start = time.perf_counter()
        anchor_text = (anchor_text or chunk.content or "").strip()
        generation_context = (generation_context or chunk.content or "").strip()
        context_metadata = dict(context_metadata or {})
        self.generation_language = resolve_generation_language(
            self.source_language,
            anchor_text or generation_context,
        )
        self.last_timings["input_preparation_sec"] = self._elapsed(step_start)
        self.last_metrics.update({
            "anchor_chars": len(anchor_text),
            "generation_context_chars": len(generation_context),
            "generation_language": self.generation_language,
            "model_enabled": self.model is not None,
        })

        if assessment.decision == Decision.REJECT:
            self.last_diagnostics.append({
                "stage": "assessment",
                "accepted": False,
                "reason": "assessment_reject",
            })
            self.last_metrics["assessment_rejected"] = True
            self.last_timings["total_sec"] = self._elapsed(total_start)
            self._set_progress(stage="completed", completed=0, total=0, started_at=total_start)
            return []

        # Unified mode replaces all six intermediate task/style decision steps.
        # Bounded planning/coverage calls per chunk; the existing generator semaphore
        # and parallel worker pool continue to control concurrency unchanged.
        unified_mode = (
            self.model is not None and
            os.getenv("SFT_UNIFIED_SEMANTIC_PLANNING", "1").strip().lower() not in {"0", "false", "off"}
        )
        if unified_mode:
            from unified_semantic_planner import UnifiedSemanticPlanner, UNIFIED_TASKS
            from diversity_engine import ContentProfile
            allowed = None
            if self.forced_tasks:
                allowed = {str(getattr(x, 'value', x)) for x in self.forced_tasks}
                allowed &= {x.value for x in UNIFIED_TASKS}
                if not allowed:
                    self.last_diagnostics.append({"stage": "unified_planner", "accepted": False,
                                                  "reason": "forced_tasks_incompatible_with_new_taxonomy"})
                    self.last_timings["total_sec"] = self._elapsed(total_start)
                    return []
            generation_config = {
                "temperature": self.default_temp if self.default_temp is not None else 0.35,
                "max_tokens": self.max_tokens, "chunk_id": chunk.chunk_id,
                "generation_language": self.generation_language,
                "source_language": self.source_language, "target_language": self.target_language,
                "anchor_chars": len(anchor_text), "generation_context_chars": len(generation_context),
                "planner_mode": "unified_v1",
            }
            section = chunk.metadata.get("section") or chunk.metadata.get("section_path") or ""
            if isinstance(section, list):
                section = ' / '.join(map(str, section))
            planning_start = time.perf_counter()
            # The unified call needs enough output budget for several complete
            # evidence+style plans. Independent of generator's response budget.
            unified_tokens = max(512, int(os.getenv("SFT_UNIFIED_PLANNER_MAX_TOKENS", "5000")))
            critic_enabled = os.getenv("SFT_SEMANTIC_TASK_CRITIC", "0").strip().lower() in {"1", "true", "yes", "on"}
            # One planning call for a short candidate pool; NOT one call per skill.
            candidate_limit = min(12, max(self.max_semantic_targets,
                int(os.getenv("SFT_TASK_CRITIC_CANDIDATES", "6")))) if critic_enabled else self.max_semantic_targets
            assignments, planner_diag = UnifiedSemanticPlanner().plan(
                self.model, anchor_text=anchor_text, generation_context=generation_context,
                max_targets=candidate_limit, output_language=self.generation_language,
                max_tokens=unified_tokens, source_section=str(section), allowed_tasks=allowed,
                recover_empty=os.getenv('SFT_ZERO_TARGET_RECOVERY', '1') != '0',
            )
            self.last_timings["unified_semantic_planner_sec"] = self._elapsed(planning_start)
            # A bounded planner recovery is a real model call; report it
            # accurately rather than pretending each chunk uses one call.
            for _ in range(max(1, int(planner_diag.get('llm_calls', 1)))):
                self._inc_metric("llm_calls")
            self.last_metrics['unified_planner_llm_calls'] = planner_diag.get('llm_calls', 1)
            self.last_metrics['unified_planner_recovery_attempted'] = planner_diag.get('recovery_attempted', False)
            self.last_metrics['coverage_pass_attempted'] = planner_diag.get('coverage_pass_attempted', False)
            self.last_metrics['coverage_targets_added'] = planner_diag.get('coverage_targets_added', 0)
            self.last_metrics['unified_planner_partial_json_recovery'] = planner_diag.get('partial_json_recovery', False)
            # Per-chunk funnel evidence: distinguish a genuinely empty plan from
            # targets rejected for fixable schema/evidence mismatches. Preserve
            # these small counters in Book2SFT's existing raw-result telemetry.
            self.last_metrics['unified_planner_planned_rows'] = planner_diag.get('planned_rows', 0)
            self.last_metrics['unified_planner_rejection_counts'] = planner_diag.get('rejection_counts', {})
            self.last_metrics['unified_planner_reason'] = planner_diag.get('reason', 'unknown')
            self.last_metrics['unified_planner_recovery_reason'] = planner_diag.get('recovery_reason', '')
            self.last_metrics["semantic_candidates_validated"] = len(assignments)
            if critic_enabled and assignments:
                from semantic_task_critic import SemanticTaskCritic
                critic_start = time.perf_counter()
                # Uses self.model: the SAME globally semaphore-limited wrapper.
                assignments, critic_diag = SemanticTaskCritic().review(
                    self.model, anchor_text=anchor_text, source=generation_context,
                    candidates=assignments, max_targets=self.max_semantic_targets,
                    max_tokens=max(400, int(os.getenv("SFT_TASK_CRITIC_MAX_TOKENS", "2200"))),
                )
                self._inc_metric("llm_calls")
                self.last_timings["semantic_task_critic_sec"] = self._elapsed(critic_start)
                self.last_diagnostics.append({"stage": "semantic_task_critic", **critic_diag})
                self.last_metrics["semantic_critic_selected"] = len(assignments)
                self.last_metrics["semantic_critic_rejected"] = max(
                    0, self.last_metrics["semantic_candidates_validated"] - len(assignments))
                self._set_progress(stage="semantic_task_critic", completed=1, total=1,
                                   started_at=total_start, extra={"targets_approved": len(assignments)})
            elif critic_enabled:
                self.last_diagnostics.append({"stage": "semantic_task_critic", "accepted": False,
                                              "reason": "no_valid_planner_candidates", "llm_call_skipped": True})
            self.last_metrics.update({
                "semantic_task_critic_enabled": critic_enabled,
                "semantic_candidate_limit": candidate_limit,
                "planner_mode": "unified_v1", "semantic_targets_planned": len(assignments),
                "assignments_total": len(assignments), "assignments_completed": 0,
                "tasks_total": len(set(t.value for _, t in assignments)),
            })
            self.last_diagnostics.append({"stage": "unified_semantic_planner", **planner_diag,
                                          "assignments": [{"target_id": x.target_id,
                                                           "task": task.value,
                                                           "question_blueprint": x.question_blueprint}
                                                          for x, task in assignments]})
            self._set_progress(stage="unified_semantic_planner", completed=1, total=1,
                               started_at=total_start,
                               extra={"targets_planned": len(assignments)})
            if not assignments:
                # FAIL CLOSED: never fall back to arbitrary Regex task roulette.
                self.last_metrics["unified_fail_closed"] = True
                self.last_timings["total_sec"] = self._elapsed(total_start)
                self._set_progress(stage="completed", completed=0, total=0, started_at=total_start)
                return []
            content_profile = ContentProfile(
                content_type="llm_planned", task_support={t.value: 1.0 for _, t in assignments},
                constraint_support={}, format_support={}, training_value=1.0,
                notes=["Unified LLM planner; no Regex task classification or random style."],
            )
        else:
            step_start = time.perf_counter()
            content_profile = self.diversity_engine.profile(
                generation_context,
                assessment=assessment,
                metadata=chunk.metadata,
            )
            self.last_timings["content_profile_sec"] = self._elapsed(step_start)
            self.last_diagnostics.append({
                "stage": "content_profile",
                "accepted": content_profile.training_value > 0.20,
                "profile": content_profile.to_dict(),
                "anchor_chars": len(anchor_text),
                "generation_context_chars": len(generation_context),
                "timing_sec": self.last_timings["content_profile_sec"],
            })
            if content_profile.training_value <= 0.20:
                self.last_diagnostics.append({
                    "stage": "generation_gate",
                    "accepted": False,
                    "reason": "low_source_training_value",
                })
                self.last_metrics["generation_gate_rejected"] = True
                self.last_timings["total_sec"] = self._elapsed(total_start)
                self._set_progress(stage="completed", completed=0, total=0, started_at=total_start)
                return []

            step_start = time.perf_counter()
            tasks = self._select_tasks(assessment, content_profile)
            self.last_timings["task_selection_sec"] = self._elapsed(step_start)
            self.last_metrics["tasks_total"] = len(tasks)
            if not tasks:
                self.last_diagnostics.append({
                    "stage": "task_selection",
                    "accepted": False,
                    "reason": "no_source_supported_task",
                    "profile": content_profile.to_dict(),
                    "timing_sec": self.last_timings["task_selection_sec"],
                })
                self.last_timings["total_sec"] = self._elapsed(total_start)
                self._set_progress(stage="completed", completed=0, total=0, started_at=total_start)
                return []
            self.last_diagnostics.append({
                "stage": "task_selection",
                "accepted": True,
                "tasks": [task.value for task in tasks],
                "ranked_source_supported_tasks": list(getattr(self.task_selector, "last_ranking", [])),
                "selection_policy": getattr(self.task_selector, "policy", "custom"),
                "timing_sec": self.last_timings["task_selection_sec"],
            })
            self._set_progress(
                stage="task_selection",
                completed=1,
                total=1,
                started_at=total_start,
                extra={"tasks_total": len(tasks)},
            )

            generation_config = {
                "temperature": self.default_temp if self.default_temp is not None else 0.45,
                "max_tokens": self.max_tokens,
                "chunk_id": chunk.chunk_id,
                "generation_language": self.generation_language,
                "source_language": self.source_language,
                "target_language": self.target_language,
                "anchor_chars": len(anchor_text),
                "generation_context_chars": len(generation_context),
            }

            desired_targets = min(
                self.max_semantic_targets,
                max(len(tasks) * 2 * self.num_variations_per_task, len(tasks)),
            )
            self.last_metrics["desired_targets"] = desired_targets
            targets: List[SemanticTarget] = []
            planner_diag: Dict[str, Any] = {"accepted": False, "reason": "disabled"}
            step_start = time.perf_counter()
            if self.enable_target_planner and self.model:
                targets, planner_diag = self.target_planner.plan(
                    model=self.model,
                    anchor_text=anchor_text,
                    generation_context=generation_context,
                    allowed_tasks=tasks,
                    max_targets=desired_targets,
                    output_language=self.generation_language,
                    max_tokens=self.planner_max_tokens,
                    source_section=" / ".join(
                        str(x) for x in (chunk.metadata.get("section") or [])
                    ) if isinstance(chunk.metadata.get("section"), list) else str(
                        chunk.metadata.get("section") or chunk.metadata.get("section_path") or ""
                    ),
                )
                self._inc_metric("llm_calls")
            self.last_timings["semantic_target_planner_sec"] = self._elapsed(step_start)
            self.last_metrics["semantic_targets_planned"] = len(targets)
            self.last_diagnostics.append({
                "stage": "semantic_target_planner",
                **planner_diag,
                "timing_sec": self.last_timings["semantic_target_planner_sec"],
            })
            self._set_progress(
                stage="semantic_target_planner",
                completed=1,
                total=1,
                started_at=total_start,
                extra={"targets_planned": len(targets), "desired_targets": desired_targets},
            )

            if not targets and is_reasoning_source(anchor_text, content_profile.content_type):
                # A generic fallback cannot guarantee a complete proof / objection-answer.
                # Skipping is safer AND cheaper than serial speculative generations.
                self.last_metrics["fallback_suppressed_incomplete_reasoning"] = True
                self.last_diagnostics.append({
                    "stage": "generation_gate", "accepted": False,
                    "reason": "reasoning_target_not_verified",
                })
                self.last_timings["total_sec"] = self._elapsed(total_start)
                self._set_progress(stage="completed", completed=0, total=0, started_at=total_start)
                return []

            if not targets:
                self.last_metrics["fallback_used"] = True
                all_pairs = self._generate_fallback_by_task(
                    chunk=chunk,
                    assessment=assessment,
                    tasks=tasks,
                    content_profile=content_profile,
                    anchor_text=anchor_text,
                    generation_context=generation_context,
                    context_metadata=context_metadata,
                    standalone_sft=standalone_sft,
                    generation_config=generation_config,
                )
                step_start = time.perf_counter()
                deduped_pairs, dedup_diagnostics = deduplicate_generated_pairs(all_pairs)
                self.last_timings["semantic_dedup_sec"] = self._elapsed(step_start)
                self.last_diagnostics.extend(dedup_diagnostics)
                self.last_diagnostics.append({
                    "stage": "candidate_pool",
                    "accepted": bool(deduped_pairs),
                    "mode": "fallback_task_generation",
                    "before_semantic_dedup": len(all_pairs),
                    "after_semantic_dedup": len(deduped_pairs),
                    "timing_sec": self.last_timings["semantic_dedup_sec"],
                })
                self.last_metrics["output_pairs"] = len(deduped_pairs)
                self.last_timings["total_sec"] = self._elapsed(total_start)
                self._set_progress(
                    stage="completed",
                    completed=len(tasks),
                    total=len(tasks),
                    started_at=total_start,
                    extra={"output_pairs": len(deduped_pairs), "mode": "fallback_task_generation"},
                )
                return deduped_pairs

            self.last_metrics["fallback_used"] = False
            step_start = time.perf_counter()
            assignments = self._assign_targets_to_tasks(targets, tasks)
            self.last_timings["target_task_assignment_sec"] = self._elapsed(step_start)
            self.last_metrics["assignments_total"] = len(assignments)
            self.last_metrics["assignments_completed"] = 0
            self.last_diagnostics.append({
                "stage": "target_task_assignment",
                "accepted": bool(assignments),
                "assignments": [
                    {"target_id": target.target_id, "task": task.value}
                    for target, task in assignments
                ],
                "timing_sec": self.last_timings["target_task_assignment_sec"],
            })

        all_pairs: List[InstructionPair] = []
        targeted_wall_start = time.perf_counter()
        total_assignments = len(assignments)
        target_workers = min(self.target_generation_concurrency, max(total_assignments, 1))
        self.last_metrics["target_generation_concurrency"] = target_workers

        def _generate_one_target(assignment_index: int, target: SemanticTarget, task: TaskType) -> Dict[str, Any]:
            # PairValidator keeps mutable per-batch diagnostics and a seen set,
            # so each concurrent target gets an isolated validator. Global
            # semantic/exact deduplication still runs after all targets finish.
            local_validator = PairValidator(
                min_instruction_words=self.validator.min_instruction_words,
                min_response_words=self.validator.min_response_words,
                max_response_words=self.validator.max_response_words,
            )
            diversity_start = time.perf_counter()
            attrs = {} if unified_mode else self.diversity_engine.sample_attributes(
                f"{chunk.chunk_id}_{target.target_id}_{task.value}",
                profile=content_profile,
                task=task,
            )
            diversity_sec = self._elapsed(diversity_start)
            attempt_rows: List[Dict[str, Any]] = []
            result_pair: Optional[InstructionPair] = None
            repair_feedback = ""
            # One LLM presentation plan per semantic target; reuse on retries.
            # Set SFT_ADAPTIVE_RESPONSE_PLANNING=0 to skip the extra model call.
            plan_start = time.perf_counter()
            if unified_mode:
                response_plan = dict(target.response_plan or AdaptiveResponsePlanner.fallback())
            elif os.getenv("SFT_ADAPTIVE_RESPONSE_PLANNING", "1").strip().lower() in ("0", "false", "off"):
                response_plan = AdaptiveResponsePlanner.fallback()
            else:
                response_plan = self.adaptive_response_planner.plan(
                    self.model, task=task, target=target, anchor_text=anchor_text,
                    source_context=generation_context,
                    max_tokens=int(os.getenv("SFT_RESPONSE_PLAN_MAX_TOKENS", "768")),
                )
            response_plan_sec = self._elapsed(plan_start)

            for attempt in range(1, self.max_generation_attempts + 1):
                attempt_start = time.perf_counter()
                prompt_start = time.perf_counter()
                prompt = self.prompt_builder.build_targeted(
                    task=task,
                    anchor_text=anchor_text,
                    generation_context=generation_context,
                    target=target,
                    attributes=attrs if attempt == 1 else {},
                    output_language=self.generation_language,
                    standalone_sft=standalone_sft,
                    repair_feedback=repair_feedback,
                    response_plan=response_plan,
                )
                prompt_sec = self._elapsed(prompt_start)

                temp = self._generation_temperature(attempt)
                llm_start = time.perf_counter()
                raw_output = self.model.generate(
                    prompt,
                    temperature=temp,
                    max_tokens=self.max_tokens,
                ) if self.model else self._mock_generate(task, self.generation_language)
                llm_sec = self._elapsed(llm_start)

                parse_start = time.perf_counter()
                pairs = self.parser.parse(
                    raw_output,
                    chunk_id=chunk.chunk_id,
                    task_type=task,
                    source_text=generation_context,
                )[:1]
                parse_sec = self._elapsed(parse_start)

                metadata_start = time.perf_counter()
                for pair in pairs:
                    self._attach_pair_metadata(
                        pair,
                        attrs=attrs,
                        content_profile=content_profile,
                        target=target,
                        context_metadata=context_metadata,
                        anchor_text=anchor_text,
                        standalone_sft=standalone_sft,
                    )
                metadata_sec = self._elapsed(metadata_start)

                validation_start = time.perf_counter()
                valid_pairs = local_validator.validate_batch(
                    pairs,
                    generation_context,
                    expected_language=self.generation_language,
                )
                validation_sec = self._elapsed(validation_start)
                validation_diag = list(local_validator.last_batch_diagnostics)
                if not valid_pairs:
                    repair_feedback = ", ".join(
                        str(item.get("reason", "unknown_validation_failure"))
                        for item in validation_diag
                    ) or "malformed_output_or_no_parsed_pair"
                attempt_total_sec = self._elapsed(attempt_start)

                attempt_rows.append({
                    "stage": "targeted_generation",
                    "target_id": target.target_id,
                    "target_summary": target.summary,
                    "task_type": task.value,
                    "attempt": attempt,
                    "temperature": temp,
                    "parsed_pairs": len(pairs),
                    "valid_pairs": len(valid_pairs),
                    "timings": {
                        "prompt_build_sec": prompt_sec,
                        "llm_call_sec": llm_sec,
                        "parse_sec": parse_sec,
                        "metadata_attach_sec": metadata_sec,
                        "validation_sec": validation_sec,
                        "attempt_total_sec": attempt_total_sec,
                    },
                    "validation": validation_diag,
                    "raw_preview": raw_output[:500],
                })

                if valid_pairs:
                    candidate = valid_pairs[0]
                    if os.getenv("SFT_RESPONSE_QUALITY_GATE", "1").strip().lower() not in ("0", "false", "off") and self.model:
                        original_candidate = candidate
                        candidate, quality_report = assess_and_revise(
                            self.model, candidate, source=generation_context,
                            required_steps=target.answer_plan or [], task=task.value,
                            validator=local_validator, expected_language=self.generation_language,
                            max_tokens=int(os.getenv("SFT_RESPONSE_REVISE_MAX_TOKENS", "4096")),
                        )
                        attempt_rows[-1]["response_quality"] = quality_report
                        if candidate is None:
                            local_validator.release_instruction(original_candidate)
                            repair_feedback = "quality_gate_failed: " + str(quality_report.get("status", "unknown"))
                            continue
                        candidate.metadata["response_quality_gate"] = quality_report
                    result_pair = candidate
                    result_pair.metadata["adaptive_response_plan"] = dict(response_plan)
                    if unified_mode:
                        result_pair.metadata["unified_task_plan"] = {
                            "task": task.value,
                            "question_blueprint": target.question_blueprint,
                            "task_distinction": target.task_distinction,
                            "style": dict(response_plan),
                            "planner_mode": "unified_v1",
                        }
                    result_pair.generation_config = {
                        **generation_config,
                        "task_type": task.value,
                        "target_id": target.target_id,
                        "prompt_length": len(prompt),
                        "temperature": temp,
                        "attempt": attempt,
                    }
                    break

            return {
                "assignment_index": assignment_index,
                "target": target,
                "task": task,
                "pair": result_pair,
                "attempts": attempt_rows,
                "diversity_sampling_sec": diversity_sec,
                "response_planning_sec": response_plan_sec,
                "response_plan_origin": response_plan.get("provenance"),
                "separate_adaptive_llm_call": False if unified_mode else response_plan.get("provenance") == "llm",
            }

        futures = {}
        with ThreadPoolExecutor(max_workers=target_workers, thread_name_prefix="sft-target") as pool:
            for assignment_index, (target, task) in enumerate(assignments, start=1):
                future = pool.submit(_generate_one_target, assignment_index, target, task)
                futures[future] = (assignment_index, target, task)

            completed_targets = 0
            generated_by_index: Dict[int, InstructionPair] = {}
            for future in as_completed(futures):
                assignment_index, target, task = futures[future]
                try:
                    result = future.result()
                except Exception as exc:
                    # A single failed model call must not discard successful targets.
                    # Keep the same accounting and diagnostics schema for downstream users.
                    result = {"assignment_index": assignment_index, "target": target,
                              "task": task, "pair": None, "attempts": [],
                              "diversity_sampling_sec": 0.0}
                    self._inc_metric('target_generation_errors')
                    self.last_diagnostics.append({
                        "stage": "target_generation_error", "target_id": target.target_id,
                        "task_type": task.value, "error": f"{type(exc).__name__}: {exc}",
                    })
                completed_targets += 1

                self._add_time("diversity_sampling_sum_sec", result["diversity_sampling_sec"])
                attempts = result["attempts"]
                self._inc_metric("generation_attempts", len(attempts))
                self._inc_metric("retry_count", max(0, len(attempts) - 1))
                self._inc_metric("llm_calls", len(attempts))
                for row in attempts:
                    timings = row["timings"]
                    self._add_time("prompt_build_sum_sec", timings["prompt_build_sec"])
                    self._add_time("llm_generation_sum_sec", timings["llm_call_sec"])
                    self._add_time("parse_sum_sec", timings["parse_sec"])
                    self._add_time("metadata_attach_sum_sec", timings["metadata_attach_sec"])
                    self._add_time("validation_sum_sec", timings["validation_sec"])
                    self._inc_metric("parsed_pairs", row["parsed_pairs"])
                    self._inc_metric("valid_pairs", row["valid_pairs"])
                    row["progress"] = {
                        "completed_targets": completed_targets,
                        "targets_total": total_assignments,
                    }
                    self.last_diagnostics.append(row)

                pair = result["pair"]
                if pair is not None:
                    generated_by_index[assignment_index] = pair
                    self._inc_metric("targets_succeeded")
                else:
                    self._inc_metric("targets_failed")

                self.last_metrics["assignments_completed"] = completed_targets
                self._set_progress(
                    stage="targeted_generation",
                    completed=completed_targets,
                    total=total_assignments,
                    started_at=targeted_wall_start,
                    extra={
                        "target_id": target.target_id,
                        "task_type": task.value,
                        "generated_pairs_so_far": len(generated_by_index),
                        "target_generation_concurrency": target_workers,
                    },
                )

        all_pairs = [generated_by_index[i] for i in sorted(generated_by_index)]
        self.last_timings["targeted_generation_wall_sec"] = self._elapsed(targeted_wall_start)

        step_start = time.perf_counter()
        deduped_pairs, dedup_diagnostics = deduplicate_generated_pairs(all_pairs)
        self.last_timings["semantic_dedup_sec"] = self._elapsed(step_start)
        self.last_diagnostics.extend(dedup_diagnostics)
        self.last_diagnostics.append({
            "stage": "candidate_pool",
            "accepted": bool(deduped_pairs),
            "mode": "semantic_target_generation",
            "before_semantic_dedup": len(all_pairs),
            "after_semantic_dedup": len(deduped_pairs),
            "timing_sec": self.last_timings["semantic_dedup_sec"],
        })
        self.last_metrics["output_pairs"] = len(deduped_pairs)
        self.last_timings["total_sec"] = self._elapsed(total_start)
        self._set_progress(
            stage="completed",
            completed=total_assignments,
            total=total_assignments,
            started_at=total_start,
            extra={"output_pairs": len(deduped_pairs), "mode": "semantic_target_generation"},
        )
        return deduped_pairs

    def generate_batch(
        self,
        chunks: List[DocumentChunk],
        assessments: List[AssessmentResult]
    ) -> List[InstructionPair]:
        """Generate for multiple chunks."""
        all_pairs = []
        for chunk, assessment in zip(chunks, assessments):
            if assessment.decision != Decision.REJECT:
                pairs = self.generate(chunk, assessment)
                all_pairs.extend(pairs)
        return all_pairs

    def _mock_generate(
        self,
        task: TaskType,
        output_language: str = "en",
    ) -> str:
        """Mock generation for testing."""
        task_names = {
            TaskType.EXPLANATION: "explanation",
            TaskType.QA: "qa",
            TaskType.SUMMARIZATION: "summarization",
            TaskType.COMPARISON: "comparison",
            TaskType.HOW_TO: "how-to",
            TaskType.ANALYSIS: "analysis",
            TaskType.EXTRACTION: "extraction",
            TaskType.APPLICATION: "application",
        }
        name = task_names.get(task, "general")

        if output_language == "fa":
            return f"""Instruction: [نمونه {name}] مفهوم اصلی مطرح‌شده در متن چیست؟
Response: [نمونه] متن چند مفهوم مهم مرتبط با موضوع را همراه با جزئیات و تحلیل توضیح می‌دهد.

Instruction: [نمونه {name}] نکات کلیدی متن را توضیح دهید.
Response: [نمونه] نکات کلیدی شامل ایده اصلی، دلایل و جزئیات پشتیبان، و نتایجی است که از بحث به دست می‌آید."""

        return f"""Instruction: [MOCK {name.upper()}] What is the main concept discussed here?
Response: [MOCK] This text discusses several important concepts related to the subject matter, providing detailed information and analysis.

Instruction: [MOCK {name.upper()}] Can you explain the key points?
Response: [MOCK] The key points include: first, the main idea presented in the source text; second, supporting details and evidence; third, implications and conclusions drawn from the analysis."""
