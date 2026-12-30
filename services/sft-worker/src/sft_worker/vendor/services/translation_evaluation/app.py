# English comments only.
import os
import json
import re
import asyncio
import time
from typing import Any, Dict, List, Optional

import aiohttp
from quality_policy import standalone_problem
from genre_policy import GENRE_GUIDANCE, PUBLICATION_QUESTION_RE
from difficulty_policy import enabled as difficulty_enabled, RUBRIC, hide_difficulty, parse_rating

from fastapi import FastAPI, HTTPException
from pydantic import BaseModel, Field

app = FastAPI(title="Translation Evaluation API", version="3.4.0-grounded-longform-depth")

# =============================================================================
# INLINE API CLIENT (avoids PYTHONPATH conflict with sft-generation/)
# =============================================================================
class _Gemma4APIClient:
    def __init__(self, base_url: str, api_key: str, model_name: str, timeout: int = 180):
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key
        self.model_name = model_name
        self.timeout = aiohttp.ClientTimeout(total=timeout)

    async def generate_async(
        self,
        prompt: str,
        system_prompt: Optional[str] = None,
        temperature: float = 0.0,
        max_tokens: int = 1000,
        extra_payload: Optional[Dict[str, Any]] = None,
    ) -> str:
        messages = []
        if system_prompt:
            messages.append({"role": "system", "content": system_prompt})
        messages.append({"role": "user", "content": prompt})

        payload = {
            "model": self.model_name,
            "messages": messages,
            "temperature": temperature,
            "max_tokens": max_tokens,
            "top_p": 0.95,
        }
        if extra_payload:
            payload.update(extra_payload)

        async with aiohttp.ClientSession(timeout=self.timeout) as session:
            async with session.post(
                f"{self.base_url}/chat/completions",
                headers={"Authorization": f"Bearer {self.api_key}", "Content-Type": "application/json"},
                json=payload,
            ) as response:
                if response.status != 200:
                    error_text = await response.text()
                    raise Exception(f"HTTP {response.status}: {error_text}")
                result = await response.json()
                return result["choices"][0]["message"]["content"].strip()


class _MultiGemma4APIClient:
    def __init__(self, base_urls: List[str], api_key: str, model_name: str, timeout: int = 180):
        self.clients = [_Gemma4APIClient(url, api_key, model_name, timeout) for url in base_urls]
        self._index = 0
        self._lock = asyncio.Lock()

    async def generate_async(self, prompt: str, **kwargs) -> str:
        async with self._lock:
            client = self.clients[self._index]
            self._index = (self._index + 1) % len(self.clients)
        return await client.generate_async(prompt, **kwargs)


# =============================================================================
# CONFIGURATION
# =============================================================================
def _get_multi_client() -> _MultiGemma4APIClient:
    urls_env = os.getenv("VLLM_BASE_URLS", os.getenv("VLLM_BASE_URL", ""))
    urls = [u.strip() for u in urls_env.split(",") if u.strip()]
    if not urls:
        raise RuntimeError("No VLLM_BASE_URL or VLLM_BASE_URLS configured")

    return _MultiGemma4APIClient(
        base_urls=urls,
        api_key=os.getenv("VLLM_API_KEY", "EMPTY"),
        model_name=os.getenv("JUDGE_MODEL", os.getenv("VLLM_MODEL_NAME", "google/gemma-4-31B-it")),
        timeout=int(os.getenv("SFT_LLM_RPC_TIMEOUT", os.getenv("REQUEST_TIMEOUT_SEC", "180"))),
    )


JUDGE = _get_multi_client()

# =============================================================================
# CONSTANTS (exactly from your standalone evaluator)
# =============================================================================
MODE_TRANSLATION = "translation"
MODE_INSTRUCTION = "instruction"

ALL_METRICS = [
    "semantic_fidelity",
    "persian_naturalness",
    "translationese_free",
    "instruction_clarity",
    "groundedness",
    "terminology_consistency",
    "locale_cultural_fit",
    "style_register_match",
    "completeness",
    "self_containedness",
    "usefulness_as_sft_sample",
    "explanatory_depth",
]

TRANSLATION_WEIGHTS = {
    "semantic_fidelity": 0.25,
    "persian_naturalness": 0.18,
    "translationese_free": 0.15,
    "instruction_clarity": 0.00,
    "groundedness": 0.00,
    "terminology_consistency": 0.10,
    "locale_cultural_fit": 0.10,
    "style_register_match": 0.07,
    "completeness": 0.15,
    "self_containedness": 0.00,
    "usefulness_as_sft_sample": 0.00,
    "explanatory_depth": 0.00,
}

INSTRUCTION_WEIGHTS = {
    "semantic_fidelity": 0.05,
    "persian_naturalness": 0.08,
    "translationese_free": 0.02,
    "instruction_clarity": 0.09,
    "groundedness": 0.22,
    "terminology_consistency": 0.03,
    "locale_cultural_fit": 0.03,
    "style_register_match": 0.02,
    "completeness": 0.17,
    "self_containedness": 0.10,
    "usefulness_as_sft_sample": 0.08,
    "explanatory_depth": 0.11,
}

SYSTEM_PROMPT = """You are a strict JSON-only evaluator for Persian translation quality, Persian localization quality, and instruction-tuning data quality.
You must return only valid JSON and nothing else.
"""

TRANSLATION_EVAL_PROMPT = """You are evaluating a translation or localization pair where the target language is Persian.

Score each metric from 0 to 5:
0 = unusable
1 = very poor
2 = poor
3 = acceptable
4 = good
5 = excellent

Metric definitions:
1. semantic_fidelity: Check whether the meaning of the source is preserved in the Persian translation.
2. persian_naturalness: Check whether the Persian text is fluent, idiomatic, readable, and natural.
3. translationese_free: Check whether the Persian avoids literal or word-for-word translation patterns.
4. instruction_clarity: Use null unless an instruction pair is provided.
5. groundedness: Use null unless an output or answer must be judged against provided source/context.
6. terminology_consistency: Check whether important terms are translated correctly and consistently.
7. locale_cultural_fit: Check whether the Persian text follows Persian writing conventions and feels locally appropriate.
8. style_register_match: Check whether the requested tone or style is preserved.
9. completeness: Check whether important information is missing.
10. self_containedness: Use null unless this is an instruction pair.
11. usefulness_as_sft_sample: Use null unless this is clearly a supervised training sample.
12. explanatory_depth: Use null unless this is an instruction pair.

Rules:
- Be strict.
- Penalize omissions, hallucinations, literal translation, awkward Persian, wrong style, and wrong terminology.
- If a metric is not applicable, return null for that metric.
- Return only valid JSON.

Return this exact top-level JSON schema:
{
  "scores": {
    "semantic_fidelity": 0-5 or null,
    "persian_naturalness": 0-5 or null,
    "translationese_free": 0-5 or null,
    "instruction_clarity": 0-5 or null,
    "groundedness": 0-5 or null,
    "terminology_consistency": 0-5 or null,
    "locale_cultural_fit": 0-5 or null,
    "style_register_match": 0-5 or null,
    "completeness": 0-5 or null,
    "self_containedness": 0-5 or null,
    "usefulness_as_sft_sample": 0-5 or null,
    "explanatory_depth": 0-5 or null
  },
  "error_tags": ["tag1", "tag2"],
  "summary": "overall summary in English",
  "decision": "accept | reject"
}"""

INSTRUCTION_EVAL_PROMPT = """You are evaluating a supervised instruction-tuning sample whose target language is Persian.

SOURCE_CONTEXT is the authoritative evidence. The candidate question and answer must stay inside its semantic and evidential limits. The generation metadata may include a pre-planned semantic target and verbatim evidence. Use those fields as additional audit signals, but never treat metadata as stronger evidence than SOURCE_CONTEXT itself.

Score each applicable metric from 0 to 5 using strict calibration:
0 = unusable
1 = very poor
2 = weak / low-value
3 = acceptable but ordinary
4 = strong dataset-grade
5 = exceptional; reserve 5 for unusually strong examples and do not use it as a default

Metric definitions:
1. semantic_fidelity: If a translation was performed, check whether the candidate preserves the meaning/intent of the original generated pair. If translation was skipped, return null.
2. persian_naturalness: Is the Persian fluent, idiomatic, readable, and natural?
3. translationese_free: If a translation was performed, does the Persian avoid literal/word-for-word artifacts? If translation was skipped, return null.
4. instruction_clarity: Is the question explicit, precise, natural, and internally coherent?
5. groundedness: Judge BOTH question premises and response claims against SOURCE_CONTEXT. A high score requires every substantive claim to be directly supported or strongly entailed by the source. Unsupported examples/analogies count as unsupported claims.
6. terminology_consistency: If translation was performed, are important terms translated consistently? Otherwise return null unless there is a clear terminology problem.
7. locale_cultural_fit: Does the Persian follow normal Persian writing conventions and register?
8. style_register_match: Is the requested presentation style followed without dominating or distorting the source content?
9. completeness: Does the answer fully answer the selected question using all source elements necessary for the target? If the question asks for an argument, enumeration, objection/answer, comparison, or multi-step explanation, do not award 4-5 when a required premise, item, distinction, or conclusion is omitted.
10. self_containedness: If metadata.standalone_sft is true, can the Instruction be understood without seeing an unnamed passage? Penalize vague references such as “according to the text”, “in this section”, “the above”, “the author/writer”, “some people”, or “this view” when the referent is not explicitly named in the Instruction. If standalone_sft is false, judge whether the reference is clear given the expected passage input.
11. usefulness_as_sft_sample: Would this materially improve a general-purpose SFT corpus? Score 4 for a useful complete grounded instance of its task (including simple factual, narrative, poetic or humorous text comprehension); reserve 5 for exceptional quality. Score 3 for limited instructional value, not just low difficulty. Score 1-2 for incidental publication metadata, navigation trivia, or content-free reformulations.
12. explanatory_depth: Is the answer developed to the appropriate depth for THIS semantic target and source? Reward answers that begin directly, then clearly cover the relevant source-supported reasons, conditions, distinctions, items, consequences, or conclusion. Do not reward raw length. Penalize an answer that is needlessly terse when several relevant source-supported points are available, and also penalize padding, repetition, or expansion beyond the source. For inherently simple factual/extraction targets, a concise complete answer can still score 4-5.

SOURCE-GROUNDED HARD RULES:
- The Instruction must be answerable from SOURCE_CONTEXT without outside knowledge.
- The Instruction must not introduce an unsupported premise, relation, chronology, comparison, causal claim, advantage/disadvantage, misconception, historical context, application, or technical framing.
- Every substantive Response claim must be supported by SOURCE_CONTEXT.
- If generation metadata contains semantic_target.answer_plan, treat its source-verifiable required items as a coverage checklist, not as independent evidence. SOURCE_CONTEXT remains authoritative. A rich target that omits multiple required source-supported points should be penalized for completeness/explanatory_depth.
- Longer is not automatically better. Reject unsupported expansion, invented connective claims, and repetitive padding. The goal is richer use of relevant source evidence, not more model knowledge.
- Do NOT accept an invented example or analogy merely because the core answer is correct. If an analogy/example is not present in SOURCE_CONTEXT, tag unnecessary_external_example and reject. This rule is especially strict for extraction and factual QA.
- If a semantic target is an argument_chain, enumeration, objection_answer, definition_chain, or comparison_chain, verify that the response includes the semantic core needed by the question rather than an orphan premise or isolated member.
- Code/pseudocode is invalid when SOURCE_CONTEXT is not code/algorithmic material.
- A table of contents, bibliography, metadata page, or list does not justify deeper causal/analytical claims unless those relations are explicit.
- Teacher-student, chat, interview, exam, and flashcard voice are allowed as presentation, but a single-turn sample must not contain a self-authored multi-turn transcript inside the response.
- Never accept references to SFT, DPO, prompt construction, training-data generation, or the generation process unless SOURCE_CONTEXT itself is explicitly about those topics.
- For general SFT, reject questions whose answer target is merely incidental metadata of the source publication (its ISBN, publisher contact, cover price, catalog identifier, copyright notice or page navigation). Substantive prices, locations, names, communication details and historical facts within the source content remain eligible.
- For poetry, do not reward unsupported claims about author intent, psychology, symbolism, or biography.
- For narrative, motives/causes must be explicit or strongly entailed by SOURCE_CONTEXT. For humor and satire, preserve setup/punchline, ambiguity and tone where relevant; distinguish story or satirical statements from factual reportage.
- For religious text, preserve attribution and do not import doctrine/commentary absent from SOURCE_CONTEXT.

Use these error tags when applicable:
- unanswerable_from_source
- unsupported_question_premise
- unsupported_response_claim
- invented_relationship
- unnecessary_external_example
- code_not_supported_by_source
- style_overreach
- multi_turn_format_leakage
- meta_contamination
- incomplete_core_answer
- incomplete_argument
- incomplete_enumeration
- orphan_premise_question
- missing_required_conclusion
- ambiguous_referent
- context_dependent_instruction
- low_value_metadata_question
- toc_or_navigation_trivia
- unsupported_literary_interpretation
- under_explained_response
- unsupported_expansion
- repetitive_padding

Decision rules:
- decision MUST be reject if any hard error tag above applies.
- decision MUST be reject if groundedness < 3.8.
- decision MUST be reject if completeness < 3.7.
- decision MUST be reject if self_containedness < 3.7 when standalone_sft is true.
- decision MUST be reject if instruction_clarity < 3.8 (the service may configure a stricter minimum).
- decision MUST be reject if usefulness_as_sft_sample < 3.5.
- decision MUST be reject if explanatory_depth < 3.4.
- A score of 5 should be rare; a useful, complete, ordinary grounded pair can score 4 in usefulness regardless of genre or difficulty.
- Strong stylistic diversity cannot compensate for weak source fidelity or incomplete reasoning.
- If a metric is not applicable, return null.
- Return only valid JSON.

Return this exact top-level JSON schema:
{
  "scores": {
    "semantic_fidelity": 0-5 or null,
    "persian_naturalness": 0-5 or null,
    "translationese_free": 0-5 or null,
    "instruction_clarity": 0-5 or null,
    "groundedness": 0-5 or null,
    "terminology_consistency": 0-5 or null,
    "locale_cultural_fit": 0-5 or null,
    "style_register_match": 0-5 or null,
    "completeness": 0-5 or null,
    "self_containedness": 0-5 or null,
    "usefulness_as_sft_sample": 0-5 or null,
    "explanatory_depth": 0-5 or null
  },
  "error_tags": ["tag1", "tag2"],
  "summary": "brief overall summary in English",
  "decision": "accept | reject"
}"""

# =============================================================================
# HELPERS
# =============================================================================
MAX_RETRIES = 30
BASE_RETRY_DELAY = 2.0


def select_weights(mode: str) -> Dict[str, float]:
    return TRANSLATION_WEIGHTS if mode == MODE_TRANSLATION else INSTRUCTION_WEIGHTS


def weighted_score(scores: Dict[str, Optional[float]], mode: str) -> float:
    weights = select_weights(mode)
    numerator = 0.0
    denominator = 0.0
    for metric_name, weight in weights.items():
        value = scores.get(metric_name)
        if value is None or weight <= 0:
            continue
        numerator += float(value) * weight
        denominator += weight
    if denominator == 0.0:
        return 0.0
    return round(numerator / denominator, 4)


def selection_quality_score(scores: Dict[str, Optional[float]], weighted: float) -> float:
    """Ranking-only score with more spread than the pass/fail weighted average.

    This never changes evaluator acceptance thresholds.  It exists only so the
    book-level selector can rank two already-valid samples without treating a
    saturated 4.9/5.0 average as meaningful separation.
    """
    def value(name: str, fallback: float) -> float:
        raw = scores.get(name)
        try:
            return fallback if raw is None else float(raw)
        except Exception:
            return fallback

    grounded = value("groundedness", weighted)
    complete = value("completeness", weighted)
    self_contained = value("self_containedness", weighted)
    clear = value("instruction_clarity", weighted)
    useful = value("usefulness_as_sft_sample", weighted)
    natural = value("persian_naturalness", weighted)
    depth = value("explanatory_depth", weighted)
    critical_min = min(grounded, complete, self_contained, clear, depth)
    critical_avg = (grounded + complete + self_contained + clear + depth) / 5.0
    score = (
        0.32 * critical_min
        + 0.25 * critical_avg
        + 0.16 * useful
        + 0.10 * natural
        + 0.10 * depth
        + 0.07 * weighted
    )
    return round(max(0.0, min(5.0, score)), 4)


def final_decision(
    mode: str,
    scores: Dict[str, Optional[float]],
    weighted: float,
    raw_decision: str,
    error_tags: Optional[List[str]] = None,
) -> str:
    error_tags = {str(x).strip().lower() for x in (error_tags or [])}

    if mode == MODE_TRANSLATION:
        critical = ["semantic_fidelity", "persian_naturalness", "translationese_free", "completeness"]
        hard_tags = set()
        min_weighted = 3.3
    else:
        critical = ["instruction_clarity", "groundedness", "completeness", "self_containedness", "persian_naturalness", "usefulness_as_sft_sample", "explanatory_depth"]
        hard_tags = {
            "unanswerable_from_source",
            "unsupported_question_premise",
            "unsupported_response_claim",
            "invented_relationship",
            "unnecessary_external_example",
            "code_not_supported_by_source",
            "style_overreach",
            "multi_turn_format_leakage",
            "meta_contamination",
            "incomplete_core_answer",
            "incomplete_argument",
            "incomplete_enumeration",
            "orphan_premise_question",
            "missing_required_conclusion",
            "ambiguous_referent",
            "context_dependent_instruction",
            "context_dependent_response",
            "missing_explicit_reasoning_topic",
            "unnamed_ordinal_reasoning_reference",
            "low_value_metadata_question",
            "toc_or_navigation_trivia",
            "unsupported_literary_interpretation",
            "under_explained_response",
            "unsupported_expansion",
            "repetitive_padding",
        }
        min_weighted = 3.75

    if error_tags & hard_tags:
        return "reject"

    for metric_name in critical:
        value = scores.get(metric_name)
        if value is None:
            continue
        if mode == MODE_INSTRUCTION and metric_name == "groundedness":
            threshold = 3.8
        elif mode == MODE_INSTRUCTION and metric_name == "completeness":
            threshold = 3.7
        elif mode == MODE_INSTRUCTION and metric_name == "self_containedness":
            threshold = 3.7
        elif mode == MODE_INSTRUCTION and metric_name == "usefulness_as_sft_sample":
            threshold = 3.5
        elif mode == MODE_INSTRUCTION and metric_name == "explanatory_depth":
            threshold = 3.4
        elif mode == MODE_INSTRUCTION and metric_name == "instruction_clarity":
            threshold = max(0.0, min(5.0, float(os.getenv("SFT_MIN_INSTRUCTION_CLARITY", "3.8"))))
        else:
            threshold = 2.5
        if value < threshold:
            return "reject"

    if raw_decision == "reject":
        return "reject"

    return "accept" if weighted >= min_weighted else "reject"


def clamp(value: float, lo: float, hi: float) -> float:
    return max(lo, min(value, hi))


def coerce_score(value: Any) -> Optional[float]:
    if value is None:
        return None
    try:
        return round(clamp(float(value), 0.0, 5.0), 4)
    except Exception:
        return None


def sanitize_unicode(obj):
    if isinstance(obj, str):
        return re.sub(r'[\ud800-\udfff]', '', obj)
    elif isinstance(obj, dict):
        return {k: sanitize_unicode(v) for k, v in obj.items()}
    elif isinstance(obj, list):
        return [sanitize_unicode(v) for v in obj]
    return obj


def extract_json_object(text: str) -> Dict[str, Any]:
    text = text.strip()
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        pass
    start = text.find("{")
    end = text.rfind("}")
    if start == -1 or end == -1 or end <= start:
        raise ValueError(f"No JSON object found in: {text[:500]}")
    return json.loads(text[start:end + 1])


def normalize_judge_output(obj: Dict[str, Any]) -> Dict[str, Any]:
    scores_in = obj.get("scores", {}) if isinstance(obj.get("scores"), dict) else {}
    normalized_scores = {metric: coerce_score(scores_in.get(metric)) for metric in ALL_METRICS}
    error_tags = obj.get("error_tags", [])
    if not isinstance(error_tags, list):
        error_tags = [str(error_tags)]
    summary = str(obj.get("summary", "")).strip()
    decision = str(obj.get("decision", "reject")).strip().lower()
    if decision not in {"accept", "reject"}:
        decision = "accept" if decision in {"keep"} else "reject"
    return {
        "scores": normalized_scores,
        "error_tags": [str(tag).strip() for tag in error_tags if str(tag).strip()],
        "summary": summary,
        "decision": decision,
    }


def build_user_prompt(
    mode: str,
    english: Dict[str, Any],
    persian: Dict[str, Any],
    source_context: str = "",
    metadata: Optional[Dict[str, Any]] = None,
) -> str:
    metadata = metadata or {}
    if mode == MODE_INSTRUCTION:
        content = {
            "mode": "instruction",
            "target_language": "fa",
            "translation_skipped": bool(metadata.get("translation_skipped", False)),
            "domain": persian.get("subject_category", "general"),
            "SOURCE_CONTEXT": source_context[:6000],
            "original_generated_pair": {
                "instruction": english.get("question", ""),
                "response": english.get("response", ""),
            },
            "candidate_pair": {
                "instruction": persian.get("question", ""),
                "response": persian.get("response", ""),
            },
            "generation_metadata": hide_difficulty(metadata.get("generation_metadata", {})),
            "PLANNED_EVIDENCE": _planned_evidence(metadata.get("generation_metadata", {})),
            "ANSWER_PLAN": ((metadata.get("generation_metadata", {}) or {}).get("semantic_target", {}) or {}).get("answer_plan", []),
            "ANSWER_DEPTH_POLICY": (metadata.get("generation_metadata", {}) or {}).get("answer_depth_policy", ""),
            "standalone_sft": bool(metadata.get("standalone_sft", True)),
            "context_assembly": metadata.get("context_assembly", {}),
        }
    else:
        source_text = f"{english.get('question', '')}\n\n{english.get('response', '')}".strip()
        translated_text = f"{persian.get('question', '')}\n\n{persian.get('response', '')}".strip()
        content = {
            "mode": "translation",
            "target_language": "fa",
            "target_style": None,
            "domain": persian.get("subject_category", "general"),
            "source_text": source_text,
            "translated_text": translated_text,
        }
    payload_block = json.dumps(content, ensure_ascii=False, indent=2)
    base_prompt = TRANSLATION_EVAL_PROMPT if mode == MODE_TRANSLATION else INSTRUCTION_EVAL_PROMPT
    if mode == MODE_INSTRUCTION:
        base_prompt += "\n\n" + GENRE_GUIDANCE
    if mode == MODE_INSTRUCTION and difficulty_enabled():
        base_prompt += "\n\n" + RUBRIC + """
Add the difficulty object to the existing top-level JSON schema; keep all quality
scores/decision unchanged. Independently rate the FINAL candidate question against
its source and answer (and source-passage input contract). Do not use any planning
estimate. If unsupported, ambiguous, or cannot rate confidently, return difficulty:null.
Do not reward a wrong answer or make a poor question seem difficult.
"""
    return f"{base_prompt}\n\nNow evaluate this sample:\n\n{payload_block}"



# =============================================================================
# EVIDENCE AUDIT HELPERS
# =============================================================================
_EVIDENCE_STOPWORDS = {
    "است", "هست", "بود", "شد", "شود", "شده", "که", "و", "یا", "از", "به", "در", "را", "با", "برای",
    "این", "آن", "یک", "چه", "چیست", "چگونه", "چرا", "می", "هم", "اما", "اگر", "پس", "بر", "اساس",
}


def _evidence_tokens(text: str) -> set:
    normalized = re.sub(r"[^0-9۰-۹a-zA-Z\u0600-\u06ff]+", " ", (text or "").lower())
    return {
        tok for tok in normalized.split()
        if len(tok) > 1 and tok not in _EVIDENCE_STOPWORDS
    }


def _planned_evidence(generation_metadata: Optional[Dict[str, Any]]) -> List[str]:
    meta = generation_metadata or {}
    target = meta.get("semantic_target", {}) or {}
    raw = target.get("evidence") or meta.get("evidence") or []
    if isinstance(raw, str):
        raw = [raw]
    return [str(x).strip() for x in raw if str(x).strip()][:5]


def evidence_audit(
    source_context: str,
    response: str,
    generation_metadata: Optional[Dict[str, Any]],
) -> Dict[str, Any]:
    evidence = _planned_evidence(generation_metadata)
    source_tokens = _evidence_tokens(source_context)
    response_tokens = _evidence_tokens(response)
    rows: List[Dict[str, Any]] = []
    supported_union: set = set()

    for snippet in evidence:
        tokens = _evidence_tokens(snippet)
        coverage = len(tokens & source_tokens) / max(len(tokens), 1) if tokens else 0.0
        supported = bool(tokens and coverage >= 0.78)
        if supported:
            supported_union |= tokens
        rows.append({
            "snippet": snippet,
            "source_token_coverage": round(coverage, 4),
            "supported_by_source": supported,
        })

    response_evidence_coverage = (
        len(response_tokens & supported_union) / max(len(response_tokens), 1)
        if response_tokens and supported_union else None
    )
    response_source_coverage = (
        len(response_tokens & source_tokens) / max(len(response_tokens), 1)
        if response_tokens and source_tokens else None
    )
    return {
        "planned_evidence_count": len(evidence),
        "supported_evidence_count": sum(1 for row in rows if row["supported_by_source"]),
        "all_planned_evidence_supported": bool(evidence) and all(row["supported_by_source"] for row in rows),
        "evidence_rows": rows,
        # Diagnostic only: paraphrases naturally lower this value, so it is not
        # a deterministic rejection threshold.
        "response_evidence_token_coverage": None if response_evidence_coverage is None else round(response_evidence_coverage, 4),
        "response_source_token_coverage": None if response_source_coverage is None else round(response_source_coverage, 4),
    }


# =============================================================================
# DETERMINISTIC GENERAL-SFT VALUE GUARDS
# =============================================================================
_TOC_TARGET_RE = re.compile(
    r"(?:فهرست\s*مطالب|در\s*فهرست|صفحه\s*چند|شماره\s*صفحه|در\s*کدام\s*صفحه|"
    r"عنوان\s*فصل|عنوان\s*بخش|toc|table\s+of\s+contents)",
    re.IGNORECASE,
)
_CONTEXT_DEPENDENT_RE = re.compile(
    r"(?:بر\s*اساس\s*(?:متن|مطالب)|طبق\s*(?:متن|مطالب)|در\s*این\s*(?:بخش|متن)|"
    r"مطالب\s*(?:فوق|بالا)|از\s*نظر\s*(?:نویسنده|نگارنده)|به\s*نظر\s*(?:نویسنده|نگارنده)|"
    r"according\s+to\s+the\s+(?:text|passage)|in\s+this\s+(?:section|passage))",
    re.IGNORECASE,
)
_ANALOGY_RE = re.compile(
    r"(?:مانند|مثل|همچون|گویی|به\s*سان|for\s+example|for\s+instance|like\s+a)",
    re.IGNORECASE,
)


def deterministic_instruction_reject(
    question: str,
    response: str,
    source_context: str,
    generation_metadata: Optional[Dict[str, Any]] = None,
    standalone_sft: bool = True,
    task_category: str = "",
) -> Optional[Dict[str, Any]]:
    """Reject obvious low-value or unsafe-to-infer targets before an LLM call."""
    generation_metadata = generation_metadata or {}
    profile = generation_metadata.get("content_profile", {}) or {}
    content_type = str(profile.get("content_type", ""))
    q = question or ""
    a = response or ""

    if standalone_sft:
        target_topic = str((generation_metadata.get("semantic_target") or {}).get("topic") or "")
        dependency_type = str((generation_metadata.get("semantic_target") or {}).get("dependency_type") or "")
        quality_problem = standalone_problem(q, a, target_topic, dependency_type)
        if quality_problem:
            return {
                "tag": quality_problem,
                "summary": "Rejected because a standalone question/answer uses a source-dependent reference or omits its specific reasoning topic.",
            }

    audit = evidence_audit(source_context, a, generation_metadata)
    if audit["planned_evidence_count"] and audit["supported_evidence_count"] == 0:
        return {
            "tag": "planner_evidence_not_in_source",
            "summary": "Rejected because the generated pair's planned evidence cannot be verified in SOURCE_CONTEXT.",
        }

    effective_task = str(task_category or generation_metadata.get("task") or "").lower()
    if effective_task == "extraction":
        if _ANALOGY_RE.search(a) and not _ANALOGY_RE.search(source_context or ""):
            return {
                "tag": "unnecessary_external_example",
                "summary": "Rejected extraction response because it adds an analogy/example absent from the source.",
            }

    if PUBLICATION_QUESTION_RE.search(q):
        return {
            "tag": "low_value_metadata_question",
            "summary": "Rejected by deterministic general-SFT value guard: publication/contact metadata target.",
        }
    if _TOC_TARGET_RE.search(q):
        return {
            "tag": "toc_or_navigation_trivia",
            "summary": "Rejected by deterministic general-SFT value guard: TOC/page-navigation target.",
        }
    if content_type in {"low_value_frontmatter", "structured_list_or_toc"}:
        return {
            "tag": "toc_or_navigation_trivia" if "toc" in content_type else "low_value_metadata_question",
            "summary": f"Rejected because source profile is {content_type}.",
        }
    # Mixed metadata and literary interpretation are contextual judgments.
    # Do not reject otherwise grounded pairs merely for containing these words.
    return None


def deterministic_reject_payload(mode: str, tag: str, summary: str) -> Dict[str, Any]:
    scores = {metric: None for metric in ALL_METRICS}
    if mode == MODE_INSTRUCTION:
        scores.update({
            "persian_naturalness": 3.0,
            "instruction_clarity": 3.0,
            "groundedness": 3.0,
            "completeness": 3.0,
            "self_containedness": 2.0,
            "usefulness_as_sft_sample": 1.0,
            "explanatory_depth": 2.0,
        })
    return {
        "llm_scores": scores,
        "llm_summary": summary,
        "llm_error_tags": [tag],
        "llm_weighted_score": weighted_score(scores, mode),
        "final_score": weighted_score(scores, mode),
        "selection_quality_score": selection_quality_score(scores, weighted_score(scores, mode)) if mode == MODE_INSTRUCTION else weighted_score(scores, mode),
        "evidence_audit": {},
        "final_decision": "reject",
        "mode": mode,
        "deterministic_reject": True,
    }


# =============================================================================
# MODELS
# =============================================================================
class EvaluateRequest(BaseModel):
    mode: str = Field(default=MODE_INSTRUCTION, pattern="^(translation|instruction)$")
    id: str = ""
    english: Dict[str, Any] = Field(default_factory=dict)
    persian: Dict[str, Any] = Field(default_factory=dict)
    source_context: str = ""
    subject_category: str = "General Knowledge"
    task_category: str = "Question Answering"
    metadata: Dict[str, Any] = Field(default_factory=dict)


# =============================================================================
# ENDPOINTS
# =============================================================================
@app.get("/health")
def health() -> Dict[str, Any]:
    return {
        "status": "ok",
        "service": "translation_evaluation",
        "version": "3.4.0-grounded-longform-depth",
        "endpoints": len(JUDGE.clients),
        "model": os.getenv("JUDGE_MODEL", os.getenv("VLLM_MODEL_NAME", "unknown")),
    }


async def _evaluate(req: EvaluateRequest) -> Dict[str, Any]:
    total_start = time.perf_counter()
    timings: Dict[str, float] = {
        "evidence_audit_sec": 0.0,
        "deterministic_guard_sec": 0.0,
        "prompt_build_sec": 0.0,
        "llm_call_sum_sec": 0.0,
        "parse_normalize_sum_sec": 0.0,
        "scoring_decision_sum_sec": 0.0,
        "retry_sleep_sum_sec": 0.0,
    }
    metrics: Dict[str, Any] = {
        "attempts": 0,
        "retries": 0,
        "llm_calls": 0,
        "deterministic_reject": False,
    }

    step_start = time.perf_counter()
    audit = evidence_audit(
        req.source_context,
        req.persian.get("response", "") or req.english.get("response", ""),
        (req.metadata or {}).get("generation_metadata", {}),
    ) if req.mode == MODE_INSTRUCTION else {}
    timings["evidence_audit_sec"] = round(time.perf_counter() - step_start, 6)

    if req.mode == MODE_INSTRUCTION:
        step_start = time.perf_counter()
        guard = deterministic_instruction_reject(
            req.persian.get("question", "") or req.english.get("question", ""),
            req.persian.get("response", "") or req.english.get("response", ""),
            req.source_context,
            (req.metadata or {}).get("generation_metadata", {}),
            standalone_sft=bool((req.metadata or {}).get("standalone_sft", True)),
            task_category=req.task_category,
        )
        timings["deterministic_guard_sec"] = round(time.perf_counter() - step_start, 6)
        if guard:
            payload = deterministic_reject_payload(req.mode, guard["tag"], guard["summary"])
            payload["evidence_audit"] = audit
            metrics["deterministic_reject"] = True
            metrics["deterministic_reject_tag"] = guard["tag"]
            timings["total_sec"] = round(time.perf_counter() - total_start, 6)
            payload["telemetry"] = {"timings": timings, "metrics": metrics}
            return sanitize_unicode(payload)

    step_start = time.perf_counter()
    user_prompt = build_user_prompt(
        req.mode,
        req.english,
        req.persian,
        source_context=req.source_context,
        metadata=req.metadata,
    )
    timings["prompt_build_sec"] = round(time.perf_counter() - step_start, 6)

    last_error = None
    for attempt in range(1, MAX_RETRIES + 1):
        metrics["attempts"] = attempt
        metrics["llm_calls"] += 1
        try:
            step_start = time.perf_counter()
            raw = await JUDGE.generate_async(
                prompt=user_prompt,
                system_prompt=SYSTEM_PROMPT,
                temperature=0.0,
                max_tokens=1300 if req.mode == MODE_INSTRUCTION and difficulty_enabled() else 1000,
                extra_payload={"chat_template_kwargs": {"enable_thinking": False}},
            )
            timings["llm_call_sum_sec"] = round(
                timings["llm_call_sum_sec"] + (time.perf_counter() - step_start), 6
            )

            step_start = time.perf_counter()
            parsed = extract_json_object(raw)
            normalized = normalize_judge_output(parsed)
            timings["parse_normalize_sum_sec"] = round(
                timings["parse_normalize_sum_sec"] + (time.perf_counter() - step_start), 6
            )

            step_start = time.perf_counter()
            scores = normalized["scores"]
            w_score = weighted_score(scores, req.mode)
            decision = final_decision(
                req.mode,
                scores,
                w_score,
                normalized["decision"],
                normalized["error_tags"],
            )
            difficulty = None
            if req.mode == MODE_INSTRUCTION and difficulty_enabled() and decision == "accept":
                difficulty = parse_rating(parsed.get("difficulty"), "final_evaluator")
                if difficulty is None and os.getenv("SFT_DIFFICULTY_REQUIRE_RATING", "0") == "1":
                    decision = "reject"
                    normalized["error_tags"].append("difficulty_unrated")
            timings["scoring_decision_sum_sec"] = round(
                timings["scoring_decision_sum_sec"] + (time.perf_counter() - step_start), 6
            )
            timings["total_sec"] = round(time.perf_counter() - total_start, 6)

            return sanitize_unicode({
                "llm_scores": scores,
                "llm_summary": normalized["summary"],
                "llm_error_tags": normalized["error_tags"],
                "llm_weighted_score": w_score,
                "final_score": w_score,
                "selection_quality_score": selection_quality_score(scores, w_score) if req.mode == MODE_INSTRUCTION else w_score,
                "evidence_audit": audit,
                "final_decision": decision,
                **({"difficulty": difficulty} if req.mode == MODE_INSTRUCTION and difficulty_enabled() else {}),
                "mode": req.mode,
                "telemetry": {
                    "timings": timings,
                    "metrics": {**metrics, "success": True, "final_decision": decision},
                },
            })

        except Exception as e:
            last_error = e
            if attempt < MAX_RETRIES:
                metrics["retries"] += 1
                sleep_start = time.perf_counter()
                await asyncio.sleep(BASE_RETRY_DELAY * attempt)
                timings["retry_sleep_sum_sec"] = round(
                    timings["retry_sleep_sum_sec"] + (time.perf_counter() - sleep_start), 6
                )
            else:
                raise HTTPException(
                    status_code=502,
                    detail=f"Evaluation failed after {MAX_RETRIES} attempts: {str(last_error)}"
                )

    raise HTTPException(status_code=502, detail="Evaluation failed")


# Only the SFT instruction path is instrumented/authorized here. Other modes
# continue through the original evaluator unchanged.
from fastapi import Request
from services.ops_telemetry import configure as configure_tracing, span as trace_span
from services.ops_control import RequestControl
configure_tracing('sft-quality')

@app.post('/evaluate')
async def evaluate(req: EvaluateRequest, request: Request = None) -> Dict[str, Any]:
    if req.mode != 'instruction':
        return await _evaluate(req)
    if os.getenv('OPS_REQUIRE_SERVICE_AUTH', 'false').lower() == 'true':
        RequestControl().check(request.headers.get('X-Service-Token') if request else '')
    with trace_span('sft.quality', carrier=dict(request.headers) if request else None,
                    input=req.model_dump()) as observation:
        result = await _evaluate(req)
        if observation is not None:
            for key in ('final_score', 'selection_quality_score', 'final_decision'):
                if key in result:
                    try:
                        observation.set_attribute('quality.' + key, result[key])
                    except Exception:
                        pass
        return result
