# =============================================================================
# DIVERSITY ENGINE: source-aware constrained randomization
# =============================================================================
# The production goal is not to force every chunk into many task/format types.
# The source decides which tasks are legitimate; diversity only changes the
# presentation of a source-grounded question/answer.
# =============================================================================

from __future__ import annotations

import hashlib
import random
import re
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Sequence, Tuple


@dataclass(frozen=True)
class Persona:
    name: str
    system_prompt_addon: str
    instruction_style: str
    min_support_key: Optional[str] = None
    target_weight: float = 1.0


@dataclass(frozen=True)
class Constraint:
    name: str
    prompt_addon: str
    support_key: Optional[str] = None
    min_support: float = 0.62
    target_weight: float = 1.0
    semantic: bool = True


@dataclass(frozen=True)
class FormatSpec:
    name: str
    prompt_addon: str
    support_key: Optional[str] = None
    min_support: float = 0.55
    target_weight: float = 1.0


@dataclass
class ContentProfile:
    content_type: str
    task_support: Dict[str, float]
    constraint_support: Dict[str, float]
    format_support: Dict[str, float]
    signals: Dict[str, bool] = field(default_factory=dict)
    notes: List[str] = field(default_factory=list)
    training_value: float = 1.0
    risk_flags: List[str] = field(default_factory=list)

    def task_score(self, task: Any) -> float:
        key = getattr(task, "value", str(task))
        return float(self.task_support.get(key, 0.0))

    def support(self, key: Optional[str], default: float = 1.0) -> float:
        if not key:
            return default
        if key in self.constraint_support:
            return float(self.constraint_support[key])
        if key in self.format_support:
            return float(self.format_support[key])
        if key in self.task_support:
            return float(self.task_support[key])
        return 0.0

    def to_dict(self) -> Dict[str, Any]:
        return {
            "content_type": self.content_type,
            "task_support": self.task_support,
            "constraint_support": self.constraint_support,
            "format_support": self.format_support,
            "signals": self.signals,
            "notes": self.notes,
            "training_value": self.training_value,
            "risk_flags": self.risk_flags,
        }


class ContentAffordanceProfiler:
    """Cheap Persian-aware profiler for task eligibility and source value.

    The profiler is deliberately conservative.  A task is enabled only when the
    source itself contains the evidence needed for that task.  Front matter and
    TOC-like chunks are explicitly recognized so downstream generation does not
    turn ISBNs, addresses, phone numbers, page numbers, or publisher metadata
    into general-purpose SFT examples.
    """

    _BIBLIO = re.compile(
        r"(?:نویسنده|مترجم|ویراستار|ناشر|چاپ\s*(?:اول|دوم|سوم|چهارم|پنجم)?|"
        r"شمارگان|طراح\s*جلد|کتابشناسی|شابک|ISBN|فیپا|رده\s*بندی|"
        r"شماره\s*کتابشناسی|publisher|author|editor|edition|isbn)",
        re.IGNORECASE,
    )
    _CONTACT_META = re.compile(
        r"(?:آدرس|نشانی|تلفن|دورنگار|فکس|ایمیل|پست\s*الکترونیک|وب\s*سایت|"
        r"www\.|https?://|@|فروشگاه|مرکز\s*پخش|مرکز\s*توزیع|صندوق\s*پستی|"
        r"قیمت|بها|ریال|تومان|چاپخانه|لیتوگرافی|صحافی|all rights reserved|copyright)",
        re.IGNORECASE,
    )
    _TOC = re.compile(r"(?:فهرست\s*مطالب|فهرست|contents|table\s+of\s+contents)", re.IGNORECASE)
    _TOC_LINE = re.compile(r"^.{2,90}\s+[۰-۹0-9]{1,4}\s*$")
    _PROCEDURE = re.compile(
        r"(?:گام\s*(?:اول|دوم|سوم|\d+)|مرحله\s*(?:اول|دوم|سوم|\d+)|"
        r"روش\s*کار|مراحل\s*(?:کار|اجرا|انجام)|دستورالعمل|"
        r"step\s*\d+|procedure|instructions?)",
        re.IGNORECASE,
    )
    _SEQUENCE = re.compile(r"(?:ابتدا|سپس|بعد\s*از\s*آن|در\s*ادامه|first|then|next)", re.IGNORECASE)
    # Logical proof stages are not executable user instructions. Distinguish
    # them from genuinely practical sequences without changing reasoning text.
    _PRACTICAL_ACTION = re.compile(
        r"(?:نصب|راه\s*انداز|کلیک|فشار\s*دهید|انتخاب\s*کنید|وارد\s*کنید|"
        r"ذخیره\s*کنید|اجرا\s*کنید|باز\s*کنید|ایجاد\s*کنید|ساخت\s*\w*|"
        r"وصل\s*کنید|متصل\s*کنید|تنظیم\s*کنید|مدیریت\s*کنید|"
        r"برنامه\s*ریزی\s*کنید|تیم\s*تشکیل\s*دهید|"
        r"install|click|configure|save\s+the|connect|open\s+the|set\s+up)",
        re.IGNORECASE,
    )
    _APPLIED_CASE = re.compile(
        r"(?:برای\s*حل\s*(?:یک\s*)?مسئله|در\s*عمل|در\s*شرایط\s*واقعی|"
        r"برای\s*این\s*کار|برای\s*انجام\s*این\s*کار|مثال\s*کاربردی|"
        r"در\s*صورت\s*بروز|in\s+practice|use\s+case|applied\s+example)",
        re.IGNORECASE,
    )
    _ARGUMENT = re.compile(
        r"(?:زیرا|بنابراین|از\s*این\s*رو|در\s*نتیجه|دلیل|برهان|استدلال|"
        r"مقدمه|نتیجه|اشکال|پاسخ|اعتراض|اثبات|رد\s*می|"
        r"because|therefore|argument|proof|premise|conclusion)",
        re.IGNORECASE,
    )
    _COMPARISON = re.compile(
        r"(?:تفاوت|مقایسه|در\s*مقابل|برخلاف|از\s*یک\s*سو|از\s*سوی\s*دیگر|"
        r"فرق|شباهت|versus|\bvs\.?\b|compare|difference|whereas)",
        re.IGNORECASE,
    )
    _HISTORY = re.compile(
        r"(?:تاریخ|تاریخی|قرن|در\s*سال|سده|دوره\s*تاریخی|"
        r"histor(?:y|ical)|century|historical\s+period)",
        re.IGNORECASE,
    )
    _MISCONCEPTION = re.compile(
        r"(?:اشتباه|خطا|تصور\s*نادرست|پندار|شبهه|اعتراض|مغالطه|"
        r"misconception|mistake|objection|fallacy)",
        re.IGNORECASE,
    )
    _PROS_CONS = re.compile(
        r"(?:مزایا|معایب|فواید|مضرات|نقاط\s*قوت|نقاط\s*ضعف|"
        r"advantages?|disadvantages?|pros?\s+and\s+cons?)",
        re.IGNORECASE,
    )
    _EXAMPLE = re.compile(r"(?:برای\s*مثال|مثلاً|مثلا|نمونه|for\s+example|e\.g\.)", re.IGNORECASE)
    _APPLICATION = re.compile(
        r"(?:کاربرد|به\s*کار\s*می|استفاده\s*می|در\s*عمل|حل\s*مسئله|"
        r"application|apply|use\s+case|in\s+practice)",
        re.IGNORECASE,
    )
    _CODE = re.compile(
        r"(?:```|\bdef\s+\w+\s*\(|\bclass\s+\w+|\bimport\s+\w+|"
        r"\bfunction\s+\w+|\bSELECT\s+.+\bFROM\b|\{\s*[\"']?\w+[\"']?\s*:)",
        re.IGNORECASE | re.DOTALL,
    )
    _DEFINITION = re.compile(
        r"(?:عبارت\s*است\s*از|تعریف|یعنی|نامیده\s*می|مراد\s*از|"
        r"is\s+defined\s+as|means|definition)",
        re.IGNORECASE,
    )
    _HEADING = re.compile(r"(?m)^\s*(?:#{1,4}\s+|فصل\s+|گفتار\s+|بخش\s+|مرحله\s+|[الف-ی]\s*[\.\)]|\d+\s*[\.\)])")
    _POETRY = re.compile(r"(?:غزل|شعر|شاعر|بیت|ابیات|مثنوی|قصیده|رباعی|دوبیتی|ترانه)", re.IGNORECASE)
    _NARRATIVE = re.compile(
        r"(?:داستان|رمان|روایت|شخصیت|قهرمان|راوی|گفت|پرسید|پاسخ\s*داد|"
        r"story|novel|character|narrator|said|asked)",
        re.IGNORECASE,
    )
    _RELIGIOUS = re.compile(
        r"(?:قرآن|سوره|آیه|حدیث|روایت|امام|رسول|پیامبر|علیه\s*السلام|"
        r"صلی\s*الله|تفسیر|فقه|کلام|شیعه|اهل\s*بیت|قال\s)",
        re.IGNORECASE,
    )
    _QA_SOURCE = re.compile(r"(?:پرسش|سؤال|سوال|پاسخ|جواب)\s*[:：]", re.IGNORECASE)

    @staticmethod
    def _clamp(value: float) -> float:
        return round(max(0.0, min(float(value), 1.0)), 3)

    @staticmethod
    def _score_from_layer2(assessment: Any, attr: str, default: float = 0.5) -> float:
        scores = getattr(assessment, "layer2_scores", None)
        if scores is None:
            return default
        try:
            return max(0.0, min(float(getattr(scores, attr)) / 5.0, 1.0))
        except Exception:
            return default

    @staticmethod
    def _metadata_ratio(lines: List[str], pattern: re.Pattern) -> float:
        if not lines:
            return 0.0
        return sum(1 for ln in lines if pattern.search(ln)) / len(lines)

    def _source_value(self, text: str, lines: List[str]) -> Tuple[float, List[str], Dict[str, float]]:
        nonempty = lines or [text]
        biblio_ratio = self._metadata_ratio(nonempty, self._BIBLIO)
        contact_ratio = self._metadata_ratio(nonempty, self._CONTACT_META)
        toc_lines = sum(1 for ln in nonempty if self._TOC_LINE.match(ln))
        toc_ratio = toc_lines / max(len(nonempty), 1)
        has_toc_label = bool(self._TOC.search(text))

        metadata_pattern = re.compile(
            rf"(?:{self._BIBLIO.pattern}|{self._CONTACT_META.pattern})",
            re.IGNORECASE,
        )
        substantive = [
            ln for ln in nonempty
            if len(ln) >= 45
            and not metadata_pattern.search(ln)
            and not self._TOC_LINE.match(ln)
        ]
        substantive_ratio = len(substantive) / max(len(nonempty), 1)

        flags: List[str] = []
        value = 1.0
        if contact_ratio >= 0.20:
            flags.append("contact_or_commercial_metadata")
            value -= 0.45
        if biblio_ratio >= 0.30:
            flags.append("bibliographic_metadata_heavy")
            value -= 0.32
        if has_toc_label and toc_ratio >= 0.25:
            flags.append("toc_heavy")
            value -= 0.45
        elif toc_ratio >= 0.50:
            flags.append("list_page_number_heavy")
            value -= 0.35
        if substantive_ratio < 0.16:
            flags.append("low_substantive_body_ratio")
            value -= 0.30

        return self._clamp(value), flags, {
            "bibliographic_line_ratio": round(biblio_ratio, 3),
            "contact_line_ratio": round(contact_ratio, 3),
            "toc_line_ratio": round(toc_ratio, 3),
            "substantive_line_ratio": round(substantive_ratio, 3),
        }

    def profile(
        self,
        text: str,
        assessment: Any = None,
        metadata: Optional[Dict[str, Any]] = None,
    ) -> ContentProfile:
        text = text or ""
        metadata = metadata or {}
        words = re.findall(r"[A-Za-z]+|[\u0600-\u06FF]+|[0-9۰-۹]+", text)
        lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
        heading_count = len(self._HEADING.findall(text))
        short_line_ratio = sum(1 for ln in lines if len(ln.split()) <= 10) / max(len(lines), 1)
        training_value, risk_flags, value_stats = self._source_value(text, lines)

        layer1_checks = getattr(assessment, "layer1_checks", {}) or {}
        assessor_class = str(layer1_checks.get("source_value_class", ""))
        if assessor_class in {"low_value_frontmatter", "toc_only"}:
            training_value = min(training_value, 0.15)
            if assessor_class not in risk_flags:
                risk_flags.append(assessor_class)
        elif assessor_class == "mixed_low_value":
            training_value = min(training_value, 0.62)
            if assessor_class not in risk_flags:
                risk_flags.append(assessor_class)

        argument_evidence = bool(self._ARGUMENT.search(text))
        practical_evidence = bool(self._PRACTICAL_ACTION.search(text))
        raw_sequence = bool(self._PROCEDURE.search(text)) or len(self._SEQUENCE.findall(text)) >= 3
        # Never interpret "first premise / second objection" as HOW_TO unless
        # the chunk also contains instructions that a reader can execute.
        actionable_procedure = raw_sequence and (not argument_evidence or practical_evidence)
        signals = {
            "bibliographic": bool(self._BIBLIO.search(text)),
            "contact_metadata": bool(self._CONTACT_META.search(text)),
            "toc": bool(self._TOC.search(text)),
            "procedural": actionable_procedure,
            "practical_actions": practical_evidence,
            "applied_case": bool(self._APPLIED_CASE.search(text)),
            "argumentative": argument_evidence,
            "comparative": bool(self._COMPARISON.search(text)),
            "historical": bool(self._HISTORY.search(text)),
            "misconception": bool(self._MISCONCEPTION.search(text)),
            "pros_cons": bool(self._PROS_CONS.search(text)),
            "has_example": bool(self._EXAMPLE.search(text)),
            "application": bool(self._APPLICATION.search(text)),
            "has_code": bool(self._CODE.search(text)),
            "definition_like": bool(self._DEFINITION.search(text)),
            "list_like": heading_count >= 3 or (len(lines) >= 5 and short_line_ratio >= 0.60),
            "long_enough_for_summary": len(words) >= 120,
            "poetry": bool(self._POETRY.search(text)) and short_line_ratio >= 0.35,
            "narrative": bool(self._NARRATIVE.search(text)),
            "religious": bool(self._RELIGIOUS.search(text)),
            "qa_source": len(self._QA_SOURCE.findall(text)) >= 2,
        }

        # Short-line literary/dialogue structures are not low-value merely
        # because they lack long prose lines. The substantive-line heuristic is
        # intended for front matter/TOC detection, not poetry or dialogue.
        if (signals["poetry"] or signals["narrative"] or signals["qa_source"]) and set(risk_flags) <= {"low_substantive_body_ratio"}:
            training_value = max(training_value, 0.92)
            risk_flags = [x for x in risk_flags if x != "low_substantive_body_ratio"]

        info = self._score_from_layer2(assessment, "information_density", 0.65)
        conceptual = self._score_from_layer2(assessment, "conceptual_richness", 0.55)
        explanatory = self._score_from_layer2(assessment, "explanatory_potential", 0.55)
        factual = self._score_from_layer2(assessment, "factual_groundedness", 0.70)
        suitability = self._score_from_layer2(assessment, "task_suitability", 0.60)

        if training_value <= 0.20:
            content_type = "low_value_frontmatter"
        elif signals["toc"] and value_stats["toc_line_ratio"] >= 0.25:
            content_type = "structured_list_or_toc"
        elif signals["has_code"]:
            content_type = "code_or_technical"
        elif signals["poetry"]:
            content_type = "poetry_or_verse"
        elif signals["narrative"] and not signals["argumentative"]:
            content_type = "narrative_or_story"
        elif signals["qa_source"]:
            content_type = "qa_reference"
        elif signals["religious"] and signals["argumentative"]:
            content_type = "religious_argumentative"
        elif signals["religious"]:
            content_type = "religious_expository"
        elif signals["procedural"]:
            content_type = "procedural"
        elif signals["argumentative"]:
            content_type = "argumentative_expository"
        elif signals["list_like"]:
            content_type = "structured_list"
        elif signals["definition_like"] or conceptual >= 0.65:
            content_type = "conceptual_expository"
        else:
            content_type = "general_expository"

        # Base support: every supported task is still filtered by TaskSelector.
        qa = max(0.55, info, factual)
        extraction = max(0.35, info)
        explanation = max(0.30, 0.65 * conceptual + 0.35 * explanatory)
        summarization = 0.78 if signals["long_enough_for_summary"] else 0.30
        comparison = 0.88 if signals["comparative"] else (0.52 if heading_count >= 4 and conceptual >= 0.75 else 0.12)
        analysis = 0.90 if signals["argumentative"] else (0.52 if conceptual >= 0.85 else 0.18)
        application = (
            0.88 if signals["application"] and (signals["applied_case"] or signals["practical_actions"])
            else (0.48 if signals["application"] else 0.08)
        )
        how_to = 0.94 if signals["procedural"] else 0.01

        # Content-specific affordances. This is the key production rule: source
        # type changes the legitimate task distribution.
        if content_type == "low_value_frontmatter":
            qa = extraction = explanation = summarization = comparison = analysis = application = how_to = 0.0
        elif content_type == "structured_list_or_toc":
            # TOC-only chunks should normally have been rejected upstream. Keep
            # support below the generation threshold as a second safety layer.
            qa = min(qa, 0.40)
            extraction = min(extraction, 0.42)
            explanation = min(explanation, 0.20)
            summarization = min(summarization, 0.25)
            comparison = analysis = application = how_to = 0.0
        elif content_type == "poetry_or_verse":
            qa = max(qa, 0.82)
            extraction = max(extraction, 0.68)
            explanation = min(max(explanation, 0.55), 0.68)
            summarization = min(summarization, 0.48)
            analysis = min(analysis, 0.52)
            comparison = min(comparison, 0.35)
            application = how_to = 0.0
        elif content_type == "narrative_or_story":
            qa = max(qa, 0.88)
            extraction = max(extraction, 0.68)
            summarization = max(summarization, 0.68 if len(words) >= 100 else 0.45)
            explanation = min(max(explanation, 0.52), 0.68)
            analysis = min(max(analysis, 0.45), 0.62)
            comparison = min(comparison, 0.42)
            application = how_to = 0.0
        elif content_type == "qa_reference":
            qa = max(qa, 0.94)
            extraction = max(extraction, 0.76)
            explanation = max(explanation, 0.62)
            summarization = min(summarization, 0.50)
            application = how_to = 0.0
        elif content_type in {"religious_expository", "religious_argumentative"}:
            qa = max(qa, 0.88)
            extraction = max(extraction, 0.68)
            explanation = max(explanation, 0.64)
            application = min(application, 0.20)
            how_to = min(how_to, 0.08)
        elif content_type == "argumentative_expository":
            explanation = max(explanation, 0.76)
            analysis = max(analysis, 0.82)
            qa = max(qa, 0.78)
        elif content_type == "procedural":
            how_to = max(how_to, 0.90)
            explanation = max(explanation, 0.68)
            application = max(application, 0.58)

        # General SFT value gates all task supports. Mixed/weak chunks can still
        # produce useful pairs, but they should not fan out into four task types.
        value_gate = max(0.0, min(1.0, 0.35 + 0.65 * min(training_value, suitability)))
        task_support = {
            "qa": self._clamp(qa * value_gate),
            "explanation": self._clamp(explanation * value_gate),
            "summarization": self._clamp(summarization * value_gate),
            "comparison": self._clamp(comparison * value_gate),
            "how_to": self._clamp(how_to * value_gate),
            "analysis": self._clamp(analysis * value_gate),
            "extraction": self._clamp(extraction * value_gate),
            "application": self._clamp(application * value_gate),
            "rewrite": 0.0,
        }

        constraint_support = {
            "with_example": 0.90 if signals["has_example"] else 0.10,
            "with_analogy": self._clamp(0.25 + 0.35 * conceptual) if content_type not in {"poetry_or_verse", "low_value_frontmatter", "structured_list_or_toc"} else 0.05,
            "step_by_step": 0.96 if signals["procedural"] else 0.05,
            "compare_contrast": comparison,
            "pros_cons": 0.95 if signals["pros_cons"] else 0.05,
            "historical_context": 0.95 if signals["historical"] else 0.05,
            "with_code": 0.98 if signals["has_code"] else 0.0,
            "common_misconception": 0.95 if signals["misconception"] else 0.05,
            "visual_description": 0.55 if signals["list_like"] and content_type not in {"structured_list_or_toc", "low_value_frontmatter"} else 0.15,
            "analogy_nature": 0.25 if conceptual >= 0.75 and content_type not in {"poetry_or_verse", "narrative_or_story"} else 0.05,
            "analogy_tech": 0.20 if conceptual >= 0.75 and content_type not in {"poetry_or_verse", "narrative_or_story"} else 0.05,
            # Long-form grounded SFT: source richness controls depth. These are
            # presentation hints only; the main generation prompt still forbids
            # padding and unsupported expansion.
            "under_100_words": 0.35 if len(words) < 55 else 0.05,
            "well_explained": 1.0,
            "elaborate": 0.95 if len(words) >= 70 else 0.70,
            "concise": 0.45,
        }

        # Response format follows the source and task. Role-play formats are kept
        # rare so the final corpus does not acquire a teacher/student tic.
        format_support = {
            "standard_qa": 1.0,
            "teacher_student": 0.56,
            "conversational_chat": 0.62,
            "exam_qa": 0.78,
            "flashcard": 0.72 if (signals["definition_like"] or content_type in {"qa_reference", "structured_list"}) else 0.42,
            "bullet_explanation": 0.82 if signals["list_like"] or signals["procedural"] else 0.58,
            "interview": 0.40,
            "step_by_step_tutorial": 0.96 if signals["procedural"] else 0.0,
            "blog_outline": 0.18,
            "tweet_thread": 0.0,
        }
        if content_type == "poetry_or_verse":
            format_support.update({"teacher_student": 0.25, "conversational_chat": 0.45, "exam_qa": 0.72, "flashcard": 0.30, "bullet_explanation": 0.42, "interview": 0.0, "blog_outline": 0.0})
        elif content_type == "narrative_or_story":
            format_support.update({"teacher_student": 0.28, "conversational_chat": 0.68, "exam_qa": 0.58, "flashcard": 0.22, "bullet_explanation": 0.38, "interview": 0.0, "blog_outline": 0.0})
        elif content_type in {"argumentative_expository", "religious_argumentative"}:
            format_support.update({"teacher_student": 0.48, "exam_qa": 0.80, "bullet_explanation": 0.72})
        elif content_type in {"structured_list_or_toc", "low_value_frontmatter"}:
            format_support = {k: (0.0 if k != "standard_qa" else 0.30) for k in format_support}

        notes: List[str] = []
        routing_flags = metadata.get("routing_flags") or metadata.get("flags") or []
        if isinstance(routing_flags, list) and routing_flags:
            notes.append("source_flags:" + ",".join(str(x) for x in routing_flags[:8]))
        if risk_flags:
            notes.append("training_value_flags:" + ",".join(risk_flags))
        if signals["poetry"]:
            notes.append("poetry: avoid claims about author intent unless explicit")
        if signals["narrative"]:
            notes.append("narrative: bounded inference only; do not invent motives/events")
        if signals["religious"]:
            notes.append("religious text: preserve attribution and source wording; no outside doctrine")
        if signals["toc"]:
            notes.append("toc/list: do not generate page-number or structure trivia")
        if not signals["has_code"]:
            notes.append("code disabled: no code evidence in source")
        notes.extend(f"{k}:{v}" for k, v in value_stats.items())

        return ContentProfile(
            content_type=content_type,
            task_support=task_support,
            constraint_support=constraint_support,
            format_support=format_support,
            signals=signals,
            notes=notes,
            training_value=training_value,
            risk_flags=risk_flags,
        )


class AttributeInjector:
    """Sample diverse compatible presentation attributes.

    Semantic compatibility is a hard gate. Surface diversity is intentionally
    modest: most examples remain plain single-turn QA/explanation, while a small
    minority vary audience/voice/format.
    """

    PERSONAS: Sequence[Persona] = [
        Persona("neutral_user", "Answer as a clear, direct assistant.", "like a normal user asking a clear question", target_weight=8.0),
        Persona("curious_student", "Answer patiently and precisely without theatrical teacher language.", "like a curious learner", target_weight=0.8),
        Persona("expert_teacher", "Answer as a precise educator; avoid greetings and filler.", "like a learner asking an expert", target_weight=0.6),
        Persona("researcher", "Answer as a precise research assistant.", "like a researcher seeking source-grounded details", target_weight=0.45),
        Persona("skeptic", "Answer a skeptical but source-grounded question; do not invent objections.", "like a skeptic testing an explicit claim", min_support_key="analysis", target_weight=0.20),
        Persona("practitioner", "Answer from a practical perspective only when the source contains a procedure or application.", "like a practitioner asking for usable guidance", min_support_key="application", target_weight=0.15),
    ]

    AUDIENCES: Sequence[Tuple[str, float]] = [
        ("a general reader", 5.0),
        ("a university undergraduate", 1.8),
        ("a complete beginner", 1.0),
        ("a graduate student", 0.8),
        ("someone who wants a clear, well-explained answer", 1.4),
        ("someone who needs a concise answer", 0.15),
    ]

    CONSTRAINTS: Sequence[Constraint] = [
        Constraint(
            "well_explained",
            "Give a reader-friendly answer that starts directly, then develops all relevant source-supported points clearly without adding outside knowledge.",
            semantic=False,
            target_weight=2.4,
        ),
        Constraint(
            "elaborate",
            "Develop the answer enough to explain the source-supported reasoning, distinctions, or components; never invent material merely to make it longer.",
            semantic=False,
            target_weight=1.8,
        ),
        Constraint(
            "concise",
            "Be direct and avoid greetings or filler, but do not make the answer terse when the source supports a fuller explanation.",
            semantic=False,
            target_weight=0.18,
        ),
        Constraint(
            "under_100_words",
            "Use a compact answer only when the semantic target is inherently simple and the source does not support useful additional explanation.",
            semantic=False,
            target_weight=0.03,
        ),
        Constraint("with_example", "Use an example only if that example is explicitly present in the source; otherwise omit it.", "with_example", target_weight=0.35),
        Constraint("with_analogy", "After the grounded answer, optionally add one short analogy with no new factual claims.", "with_analogy", target_weight=0.12),
        Constraint("step_by_step", "Use numbered steps only if the source itself describes a process or sequence.", "step_by_step", target_weight=0.40),
        Constraint("compare_contrast", "Compare only concepts for which the source explicitly provides comparable information.", "compare_contrast", target_weight=0.38),
        Constraint("pros_cons", "State pros/cons only if the source explicitly gives advantages/disadvantages.", "pros_cons", target_weight=0.12),
        Constraint("historical_context", "Include historical context only when it is explicitly present in the source.", "historical_context", target_weight=0.10),
        Constraint("with_code", "Use code/pseudocode only when the source itself contains code or an algorithm.", "with_code", min_support=0.90, target_weight=0.08),
        Constraint("common_misconception", "Address a misconception only if the source explicitly mentions it.", "common_misconception", target_weight=0.15),
    ]

    FORMATS: Sequence[FormatSpec] = [
        FormatSpec("standard_qa", "Plain single-turn question and answer.", target_weight=8.0),
        FormatSpec("exam_qa", "Exam-style question with a direct model answer.", target_weight=0.75),
        FormatSpec("bullet_explanation", "Use bullets only when they improve clarity or mirror explicit source structure.", target_weight=0.65),
        FormatSpec("conversational_chat", "Natural single-turn chat with no greetings or multi-turn transcript.", target_weight=0.40),
        FormatSpec("teacher_student", "A learner asks one question and the response gives only the answer; avoid 'استاد/فرزندم' filler.", target_weight=0.25),
        FormatSpec("flashcard", "Compact factual question and answer without front/back labels.", target_weight=0.22),
        FormatSpec("step_by_step_tutorial", "Numbered steps only for genuinely procedural source material.", "step_by_step_tutorial", min_support=0.80, target_weight=0.18),
        FormatSpec("interview", "One concise interview question and one direct answer; no transcript.", "interview", min_support=0.55, target_weight=0.08),
        FormatSpec("blog_outline", "Compact structured answer only when strongly supported by the source.", "blog_outline", min_support=0.70, target_weight=0.03),
        FormatSpec("tweet_thread", "Do not use this format in production SFT.", "tweet_thread", min_support=0.99, target_weight=0.0),
    ]

    def __init__(
        self,
        seed: Optional[int] = None,
        semantic_constraint_probability: float = 0.20,
        surface_constraint_probability: float = 0.32,
        compatibility_threshold: float = 0.55,
        profiler: Optional[ContentAffordanceProfiler] = None,
    ):
        self.seed = seed
        self.semantic_constraint_probability = semantic_constraint_probability
        self.surface_constraint_probability = surface_constraint_probability
        self.compatibility_threshold = compatibility_threshold
        self.profiler = profiler or ContentAffordanceProfiler()
        self.used_combinations: set = set()

    def profile(self, text: str, assessment: Any = None, metadata: Optional[Dict[str, Any]] = None) -> ContentProfile:
        return self.profiler.profile(text=text, assessment=assessment, metadata=metadata)

    def _rng(self, key: str) -> random.Random:
        seed_material = f"{self.seed or 0}:{key}".encode("utf-8")
        digest = hashlib.sha256(seed_material).digest()
        return random.Random(int.from_bytes(digest[:8], "big"))

    @staticmethod
    def _weighted_choice(rng: random.Random, items: Sequence[Any], weights: Sequence[float]) -> Any:
        total = sum(max(0.0, float(w)) for w in weights)
        if total <= 0:
            return items[0]
        needle = rng.random() * total
        upto = 0.0
        for item, weight in zip(items, weights):
            upto += max(0.0, float(weight))
            if upto >= needle:
                return item
        return items[-1]

    def _eligible_personas(self, profile: ContentProfile) -> List[Persona]:
        out = []
        for persona in self.PERSONAS:
            if persona.min_support_key is None or profile.support(persona.min_support_key) >= self.compatibility_threshold:
                out.append(persona)
        return out or [self.PERSONAS[0]]

    def _eligible_formats(self, profile: ContentProfile) -> List[FormatSpec]:
        out = []
        for fmt in self.FORMATS:
            support = profile.format_support.get(fmt.name, 1.0 if fmt.support_key is None else 0.0)
            threshold = max(self.compatibility_threshold, fmt.min_support)
            if support >= threshold and fmt.target_weight > 0:
                out.append(fmt)
        return out or [self.FORMATS[0]]

    def _eligible_constraints(self, profile: ContentProfile, semantic: bool) -> List[Constraint]:
        out: List[Constraint] = []
        for constraint in self.CONSTRAINTS:
            if constraint.semantic != semantic:
                continue
            support = 1.0 if constraint.support_key is None else profile.constraint_support.get(constraint.support_key, 0.0)
            if support >= max(self.compatibility_threshold, constraint.min_support):
                out.append(constraint)
        return out

    def sample_attributes(
        self,
        chunk_id: str,
        profile: Optional[ContentProfile] = None,
        task: Any = None,
    ) -> Dict[str, Any]:
        if profile is None:
            profile = ContentProfile(
                content_type="unknown",
                task_support={"qa": 1.0, "explanation": 0.7},
                constraint_support={"concise": 0.45, "under_100_words": 0.05, "well_explained": 1.0, "elaborate": 0.9},
                format_support={"standard_qa": 1.0, "exam_qa": 0.75, "bullet_explanation": 0.65},
            )

        rng = self._rng(chunk_id)
        personas = self._eligible_personas(profile)
        persona = self._weighted_choice(rng, personas, [p.target_weight for p in personas])
        audience_names = [a for a, _ in self.AUDIENCES]
        audience = self._weighted_choice(rng, audience_names, [w for _, w in self.AUDIENCES])
        formats = self._eligible_formats(profile)
        fmt = self._weighted_choice(
            rng,
            formats,
            [f.target_weight * max(profile.format_support.get(f.name, 1.0), 0.05) for f in formats],
        )

        constraints: List[Constraint] = []
        semantic_constraints = self._eligible_constraints(profile, semantic=True)
        surface_constraints = self._eligible_constraints(profile, semantic=False)
        roll = rng.random()
        if semantic_constraints and roll < self.semantic_constraint_probability:
            constraints = [self._weighted_choice(
                rng,
                semantic_constraints,
                [c.target_weight * max(profile.constraint_support.get(c.support_key or "", 1.0), 0.05) for c in semantic_constraints],
            )]
        elif surface_constraints and roll < self.semantic_constraint_probability + self.surface_constraint_probability:
            constraints = [self._weighted_choice(rng, surface_constraints, [c.target_weight for c in surface_constraints])]

        task_name = getattr(task, "value", str(task or ""))
        combo_key = f"{chunk_id}:{task_name}:{persona.name}:{audience}:{fmt.name}:{','.join(c.name for c in constraints)}"
        self.used_combinations.add(combo_key)

        return {
            "persona": persona,
            "audience": audience,
            "constraints": constraints,
            "format": fmt.name,
            "format_instruction": fmt.prompt_addon,
            "combo_key": combo_key,
            "content_profile": profile,
        }
