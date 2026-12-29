# =============================================================================
# MODULE 1: INSTRUCTION VALUE ASSESSMENT
# =============================================================================
# The assessor answers a production question: should this chunk spend SFT
# generation budget?  Pure front matter, contact information, ISBN/catalog data,
# and TOC-only chunks are low-value for a general SFT corpus even when they are
# factually dense.  Mixed chunks are preserved but marked for cautious handling.
# =============================================================================

import json
import math
import os
import re
from genre_policy import BIBLIO_LINE_RE, CONTACT_LINE_RE, GENRE_GUIDANCE
import time
from typing import Any, Dict, List, Optional, Tuple
from tqdm import tqdm

from models import DocumentChunk, AssessmentResult, Layer2Scores, Decision


PERSIAN_CHAR_RE = re.compile(r"[\u0600-\u06FF]")
LATIN_CHAR_RE = re.compile(r"[A-Za-z]")


def persian_ratio(text: str) -> float:
    persian = len(PERSIAN_CHAR_RE.findall(text or ""))
    latin = len(LATIN_CHAR_RE.findall(text or ""))
    return persian / max(persian + latin, 1)


def looks_persian(text: str, threshold: float = 0.35) -> bool:
    return persian_ratio(text or "") >= threshold


def tokenize_words(text: str) -> List[str]:
    return re.findall(r"[A-Za-z]+|[\u0600-\u06FF]+|[0-9۰-۹]+", text or "")


def count_meaningful_sentences(text: str) -> int:
    parts = re.split(r"[.!?؟]+|[\n\r]+", text or "")
    return len([s.strip() for s in parts if len(s.strip()) > 10])


class HeuristicFilter:
    """Layer 1: cheap structural/value filtering before any LLM call."""

    BIBLIO_RE = BIBLIO_LINE_RE
    CONTACT_RE = CONTACT_LINE_RE
    TOC_RE = re.compile(r"(?:فهرست\s*مطالب|table\s+of\s+contents|contents)", re.IGNORECASE)
    TOC_LINE_RE = re.compile(r"^.{2,90}\s+[۰-۹0-9]{1,4}\s*$")

    def __init__(
        self,
        min_words: int = 35,
        min_meaningful_sentences: int = 1,
        max_repetition_ratio: float = 0.76,
        min_entity_ratio: float = 0.0,
        max_url_ratio: float = 0.1,
        max_symbol_ratio: float = 0.45,
    ):
        self.min_words = min_words
        self.min_meaningful_sentences = min_meaningful_sentences
        self.max_repetition_ratio = max_repetition_ratio
        self.min_entity_ratio = min_entity_ratio
        self.max_url_ratio = max_url_ratio
        self.max_symbol_ratio = max_symbol_ratio
        self.boilerplate_patterns = [
            r"copyright\s+\d{4}",
            r"all rights reserved",
            r"privacy policy",
            r"terms of (use|service)",
            r"click here to",
            r"subscribe to our",
            r"follow us on",
            r"powered by",
            r"\d{4}\s+-\s+all rights",
        ]

    @staticmethod
    def _line_ratio(lines: List[str], pattern: re.Pattern) -> float:
        if not lines:
            return 0.0
        return sum(1 for ln in lines if pattern.search(ln)) / len(lines)

    def assess_source_value(self, text: str) -> Dict[str, object]:
        lines = [ln.strip() for ln in (text or "").splitlines() if ln.strip()]
        if not lines:
            lines = [text or ""]

        biblio_ratio = self._line_ratio(lines, self.BIBLIO_RE)
        contact_ratio = self._line_ratio(lines, self.CONTACT_RE)
        toc_lines = sum(1 for ln in lines if self.TOC_LINE_RE.match(ln))
        toc_ratio = toc_lines / max(len(lines), 1)
        has_toc = bool(self.TOC_RE.search(text or ""))

        substantive_lines = [
            ln for ln in lines
            if len(ln) >= 45
            and not self.BIBLIO_RE.search(ln)
            and not self.CONTACT_RE.search(ln)
            and not self.TOC_LINE_RE.match(ln)
        ]
        substantive_ratio = len(substantive_lines) / max(len(lines), 1)

        source_value_class = "substantive"
        flags: List[str] = []

        if contact_ratio >= 0.22:
            flags.append("contact_or_commercial_metadata")
        if biblio_ratio >= 0.32:
            flags.append("bibliographic_metadata_heavy")
        if has_toc and toc_ratio >= 0.25:
            flags.append("toc_heavy")
        elif toc_ratio >= 0.55:
            flags.append("list_page_number_heavy")
        if substantive_ratio < 0.16:
            flags.append("low_substantive_body_ratio")

        # Pure low-value chunks are rejected before spending generation/evaluator
        # calls.  Mixed chunks are kept so a substantive preface/body paragraph
        # packed with front matter is not accidentally lost.
        pure_contact = contact_ratio >= 0.28 and substantive_ratio < 0.18
        pure_biblio = biblio_ratio >= 0.45 and substantive_ratio < 0.16
        pure_toc = (has_toc and toc_ratio >= 0.32 and substantive_ratio < 0.18) or (toc_ratio >= 0.70 and substantive_ratio < 0.14)

        if pure_toc:
            source_value_class = "toc_only"
        elif pure_contact or pure_biblio:
            source_value_class = "low_value_frontmatter"
        elif flags and (contact_ratio + biblio_ratio >= 0.25 or (has_toc and toc_ratio >= 0.15)):
            source_value_class = "mixed_low_value"

        return {
            "source_value_class": source_value_class,
            "source_value_flags": flags,
            "bibliographic_line_ratio": round(biblio_ratio, 3),
            "contact_line_ratio": round(contact_ratio, 3),
            "toc_line_ratio": round(toc_ratio, 3),
            "substantive_line_ratio": round(substantive_ratio, 3),
        }

    def assess(self, chunk: DocumentChunk) -> Tuple[bool, Dict, Optional[str]]:
        checks: Dict[str, object] = {}
        text = chunk.content or ""
        is_persian = looks_persian(text)
        words = tokenize_words(text)
        checks["word_count"] = len(words)
        checks["char_count"] = len(text)
        checks["persian_ratio"] = round(persian_ratio(text), 3)
        checks["looks_persian"] = is_persian

        value_checks = self.assess_source_value(text)
        checks.update(value_checks)
        if value_checks["source_value_class"] in {"low_value_frontmatter", "toc_only"}:
            return False, checks, f"Low general-SFT source value: {value_checks['source_value_class']}"

        if len(words) < self.min_words:
            return False, checks, f"Too short: {len(words)} words < {self.min_words}"

        meaningful_sentences = count_meaningful_sentences(text)
        checks["meaningful_sentences"] = meaningful_sentences
        if meaningful_sentences < self.min_meaningful_sentences:
            return False, checks, f"Too few meaningful sentences: {meaningful_sentences}"

        unique_words = set(w.lower() for w in words)
        repetition_ratio = 1 - (len(unique_words) / max(len(words), 1))
        checks["repetition_ratio"] = round(repetition_ratio, 3)
        if repetition_ratio > self.max_repetition_ratio:
            return False, checks, f"High repetition: {repetition_ratio:.2%}"

        entity_like = len(re.findall(r"\b[A-Z][a-z]+\b|\b\d+\b|[۰-۹0-9]+", text))
        entity_ratio = entity_like / max(len(words), 1)
        checks["entity_ratio"] = round(entity_ratio, 3)
        checks["entity_ratio_hard_reject_enabled"] = bool(not is_persian and self.min_entity_ratio > 0)
        if not is_persian and self.min_entity_ratio > 0 and entity_ratio < self.min_entity_ratio:
            return False, checks, f"Low entity ratio: {entity_ratio:.3f}"

        urls = len(re.findall(r"https?://\S+|www\.\S+", text))
        url_ratio = urls / max(len(words), 1)
        checks["url_ratio"] = round(url_ratio, 3)
        if url_ratio > self.max_url_ratio:
            return False, checks, f"Too many URLs: {url_ratio:.3f}"

        symbol_ratio = len(re.findall(r"[^\w\s\u0600-\u06FF]", text)) / max(len(text), 1)
        checks["symbol_ratio"] = round(symbol_ratio, 3)
        if symbol_ratio > self.max_symbol_ratio:
            return False, checks, f"Too many symbols or markup artifacts: {symbol_ratio:.3f}"

        boilerplate_score = 0
        text_lower = text.lower()
        for pattern in self.boilerplate_patterns:
            if re.search(pattern, text_lower):
                boilerplate_score += 1
        checks["boilerplate_matches"] = boilerplate_score
        if boilerplate_score >= 3:
            return False, checks, f"Boilerplate detected: {boilerplate_score} matches"

        numbers = len(re.findall(r"\b\d+\b|[۰-۹]+", text))
        number_ratio = numbers / max(len(words), 1)
        checks["number_ratio"] = round(number_ratio, 3)
        if number_ratio > 0.60:
            return False, checks, f"Too number-heavy: {number_ratio:.1%}"

        return True, checks, None


class LLMContentAssessor:
    """Layer 2: calibrated LLM assessment for general-purpose SFT value."""

    def __init__(self, model_wrapper=None):
        self.model = model_wrapper
        self.last_timings: Dict[str, float] = {}
        self.last_metrics: Dict[str, Any] = {}

    @staticmethod
    def _elapsed(start_time: float) -> float:
        return round(time.perf_counter() - start_time, 6)

    def build_prompt(self, text: str, supporting_context: str = "") -> str:
        system = (
            "You are a strict multilingual content analyst deciding whether a source chunk is worth "
            "spending instruction-generation budget on for a general-purpose SFT corpus. Treat Persian "
            "fairly. Do not reward a chunk merely because it contains many verifiable metadata fields."
        )
        support = ("\nSUPPORTING CONTEXT (only to resolve anchor dependencies; do not score neighbor-only material):\n"
                   + supporting_context) if supporting_context else ""
        user = f"""Evaluate the following ANCHOR chunk on 5 criteria. Score each from 1 to 5.
Judge educational opportunities supported by the anchor, not the average value of unrelated surrounding material.
A complete, independently teachable concept in mixed text deserves consideration; do not reward filler.

SOURCE:
---
{text}
---
{support}

CALIBRATION:
- 5 = exceptional training value; reserve it for genuinely rich, reusable content.
- 4 = strong.
- 3 = usable but ordinary or limited.
- 2 = weak / low-value.
- 1 = unsuitable.
Do not default to 5.

Criteria:
1. information_density: meaningful content density, excluding incidental publication metadata, publisher contacts and navigation-only lists; retain substantive prices, facts and contact information when they are part of the subject.
2. conceptual_richness: concepts, relations, events, arguments, explanations, or structured knowledge worth learning.
3. explanatory_potential: whether the source supports useful explanations without importing outside knowledge.
4. factual_groundedness: whether claims/events/relations in the source are explicit enough to ground answers. Literary text can be grounded even when it is not factual reportage.
5. task_suitability: GENERAL SFT VALUE, not number of possible task labels. Pure front matter, ISBN/catalog metadata, publisher/contact information, copyright pages, or TOC-only material should score 1-2 even if factually precise.

Task suggestions must be source-supported. Do not suggest comparison without an explicit comparison target, how_to without an EXECUTABLE procedure, application without a concrete source-supported USE CASE, or analysis when it would require free interpretation.
An ordered philosophical proof is NOT a practical how_to. A list of possible uses is NOT itself an application task. A question about basic facts is NOT analysis. For arguments/proofs preserve complete premise -> objection/reply -> conclusion structure. Suggest summarization only when there are several substantive source points to compress.
{GENRE_GUIDANCE}
For religious texts, preserve attribution and do not import doctrine absent from the source.

Output valid JSON only:
{{
  "scores": {{
    "information_density": 0,
    "conceptual_richness": 0,
    "explanatory_potential": 0,
    "factual_groundedness": 0,
    "task_suitability": 0
  }},
  "average_score": 0,
  "reasoning": "brief explanation",
  "suggested_tasks": ["qa", "explanation"]
}}"""
        return f"""<start_of_turn>user
{system}

{user}<end_of_turn>
<start_of_turn>model
"""

    @staticmethod
    def parse_response(text: str) -> Optional[Dict]:
        json_match = re.search(r"\{.*\}", text, re.DOTALL)
        if not json_match:
            return None
        try:
            return json.loads(json_match.group())
        except json.JSONDecodeError:
            return None

    def assess(self, chunk: DocumentChunk, supporting_context: str = ""):
        total_start = time.perf_counter()
        self.last_timings = {}
        self.last_metrics = {
            "model_enabled": self.model is not None,
            "input_chars": len(chunk.content or ""),
        }

        if self.model is None:
            mock_start = time.perf_counter()
            result = self._mock_assess(chunk)
            self.last_timings["mock_assessment_sec"] = self._elapsed(mock_start)
            self.last_timings["total_sec"] = self._elapsed(total_start)
            self.last_metrics["parse_success"] = True
            return result

        step_start = time.perf_counter()
        prompt = self.build_prompt(chunk.content, supporting_context)
        self.last_timings["prompt_build_sec"] = self._elapsed(step_start)
        self.last_metrics["prompt_chars"] = len(prompt)

        step_start = time.perf_counter()
        raw_output = self.model.generate(prompt, temperature=0.15, max_tokens=800)
        self.last_timings["llm_call_sec"] = self._elapsed(step_start)
        self.last_metrics["raw_output_chars"] = len(raw_output or "")
        self.last_metrics["llm_calls"] = 1

        step_start = time.perf_counter()
        parsed = self.parse_response(raw_output)
        self.last_timings["parse_sec"] = self._elapsed(step_start)
        self.last_metrics["parse_success"] = bool(parsed)
        if not parsed:
            self.last_timings["total_sec"] = self._elapsed(total_start)
            return None

        step_start = time.perf_counter()
        scores_data = parsed.get("scores", {})
        keys = ("information_density", "conceptual_richness", "explanatory_potential",
                "factual_groundedness", "task_suitability")
        try:
            if not isinstance(scores_data, dict) or any(isinstance(scores_data.get(k), bool) for k in keys):
                raise ValueError("invalid score object")
            values = {k: float(scores_data[k]) for k in keys}
            if not all(math.isfinite(v) and 1 <= v <= 5 for v in values.values()):
                raise ValueError("score out of range")
        except (KeyError, TypeError, ValueError, OverflowError):
            self.last_metrics["parse_success"] = False
            self.last_metrics["score_schema_invalid"] = True
            self.last_timings["total_sec"] = self._elapsed(total_start)
            return None
        scores = Layer2Scores(**values)
        allowed = {"qa", "explanation", "summarization", "comparison", "extraction", "how_to", "analysis", "application"}
        suggested = [str(x).strip().lower().replace("-", "_") for x in (parsed.get("suggested_tasks") if isinstance(parsed.get("suggested_tasks"), list) else [])]
        suggested = [x for x in suggested if x in allowed]
        self.last_timings["result_build_sec"] = self._elapsed(step_start)
        self.last_timings["total_sec"] = self._elapsed(total_start)
        self.last_metrics["suggested_tasks_count"] = len(suggested)
        return scores, str(parsed.get("reasoning", "")), suggested

    def _mock_assess(self, chunk: DocumentChunk):
        words = len(tokenize_words(chunk.content))
        if words > 300:
            return Layer2Scores(4.0, 4.0, 4.0, 4.0, 4.0), "Rich content", ["qa", "explanation", "summarization"]
        if words > 150:
            return Layer2Scores(3.5, 3.5, 3.5, 3.5, 3.5), "Moderate content", ["qa", "explanation"]
        return Layer2Scores(3.0, 3.0, 3.0, 3.0, 3.0), "Usable short content", ["qa"]


class InstructionValueAssessor:
    """Two-layer assessor: local value gates followed by calibrated LLM judge."""

    def __init__(
        self,
        model_wrapper=None,
        heuristic_filter: Optional[HeuristicFilter] = None,
        llm_assessor: Optional[LLMContentAssessor] = None,
    ):
        self.heuristic = heuristic_filter or HeuristicFilter()
        self.llm = llm_assessor or LLMContentAssessor(model_wrapper)
        self.last_timings: Dict[str, Any] = {}
        self.last_metrics: Dict[str, Any] = {}

    @staticmethod
    def _elapsed(start_time: float) -> float:
        return round(time.perf_counter() - start_time, 6)

    def assess(self, chunk: DocumentChunk, supporting_context: str = "") -> AssessmentResult:
        total_start = time.perf_counter()
        self.last_timings = {}
        self.last_metrics = {
            "chunk_id": chunk.chunk_id,
            "input_chars": len(chunk.content or ""),
            "input_words": len(tokenize_words(chunk.content or "")),
        }

        step_start = time.perf_counter()
        passed, checks, reject_reason = self.heuristic.assess(chunk)
        self.last_timings["heuristic_filter_sec"] = self._elapsed(step_start)
        self.last_metrics["heuristic_passed"] = bool(passed)
        self.last_metrics["source_value_class"] = checks.get("source_value_class")

        if not passed:
            self.last_timings["llm_assessment_sec"] = 0.0
            self.last_timings["decision_sec"] = 0.0
            self.last_timings["total_sec"] = self._elapsed(total_start)
            self.last_metrics["llm_skipped"] = True
            self.last_metrics["final_decision"] = Decision.REJECT.value
            return AssessmentResult(
                chunk_id=chunk.chunk_id,
                decision=Decision.REJECT,
                confidence="high",
                layer1_passed=False,
                layer1_checks=checks,
                reasoning=reject_reason or "Failed heuristic/value filter",
            )

        step_start = time.perf_counter()
        llm_result = self.llm.assess(chunk, supporting_context)
        self.last_timings["llm_assessment_sec"] = self._elapsed(step_start)
        self.last_timings["llm_detail"] = dict(self.llm.last_timings)
        self.last_metrics["llm"] = dict(self.llm.last_metrics)

        if isinstance(llm_result, tuple):
            scores, reasoning, suggested_tasks = llm_result
        else:
            scores, reasoning, suggested_tasks = None, "LLM failed", []

        if scores is None:
            self.last_timings["decision_sec"] = 0.0
            self.last_timings["total_sec"] = self._elapsed(total_start)
            self.last_metrics["final_decision"] = Decision.CAUTION.value
            return AssessmentResult(
                chunk_id=chunk.chunk_id,
                decision=Decision.CAUTION,
                confidence="low",
                layer1_passed=True,
                layer1_checks=checks,
                reasoning="Heuristics passed but LLM assessment failed",
            )

        step_start = time.perf_counter()
        avg = scores.average
        suitability = scores.task_suitability
        source_value_class = str(checks.get("source_value_class", "substantive"))

        # SFT value is a gate, not just one component of an average.  This stops
        # fact-dense front matter from receiving a high overall decision.
        if suitability < 2.6:
            decision, confidence = Decision.REJECT, "high"
        elif source_value_class == "mixed_low_value" and (suitability < 3.4 or avg < 3.4):
            decision, confidence = Decision.CAUTION, "medium"
        elif avg >= 3.45 and suitability >= 3.35:
            decision, confidence = Decision.PROCEED, "high"
        elif avg >= 2.85 and suitability >= 2.8:
            decision, confidence = Decision.CAUTION, "medium"
        else:
            decision, confidence = Decision.REJECT, "high"
        # A low average is not proof that a substantive anchor has no useful fact.
        # Keep the original decision auditable; only the structural filter is a hard
        # gate in advisory mode. Planner evidence and both quality gates are unchanged.
        self.last_metrics["original_llm_decision"] = decision.value
        if (decision == Decision.REJECT and source_value_class in {"substantive", "mixed_low_value"}
                and os.getenv("SFT_ASSESSMENT_ADVISORY", "1") != "0"):
            decision, confidence = Decision.CAUTION, "low"
            self.last_metrics["advisory_override"] = True
        self.last_timings["decision_sec"] = self._elapsed(step_start)
        self.last_timings["total_sec"] = self._elapsed(total_start)
        self.last_metrics["final_decision"] = decision.value
        self.last_metrics["score_average"] = round(avg, 4)
        self.last_metrics["task_suitability"] = round(suitability, 4)
        self.last_metrics["suggested_tasks_count"] = len(suggested_tasks)

        return AssessmentResult(
            chunk_id=chunk.chunk_id,
            decision=decision,
            confidence=confidence,
            layer1_passed=True,
            layer1_checks=checks,
            layer2_scores=scores,
            suggested_tasks=suggested_tasks,
            reasoning=reasoning,
        )

    def assess_batch(self, chunks: List[DocumentChunk]) -> List[AssessmentResult]:
        results = []
        for chunk in tqdm(chunks, desc="[Stage 1] Assessing chunks", unit="chunk", colour="green"):
            results.append(self.assess(chunk))
        return results
