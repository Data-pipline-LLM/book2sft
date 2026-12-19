# English comments only.

from __future__ import annotations

import random
from dataclasses import dataclass, field
from typing import Any, Dict, Iterable, List, Optional, Tuple


TASK_TYPE_MIX_GENERAL: Dict[str, float] = {
    "open_qa": 25,
    "explanation": 18,
    "yes_no": 18,
    "comparison": 10,
    "critique": 10,
    "summarization": 7,
    "scenario_advice": 5,
    "multiple_choice": 4,
    "rewrite_style": 3,
}

SKILL_MIX_GENERAL: Dict[str, float] = {
    "factual_accuracy": 18,
    "instruction_following": 14,
    "completeness": 14,
    "reasoning_quality": 14,
    "direct_answering": 12,
    "calibrated_confidence": 10,
    "faithfulness_to_source": 8,
    "specificity": 5,
    "persian_naturalness": 3,
    "format_following": 2,
}

DEFECT_MIX_GENERAL: Dict[str, float] = {
    "plausible_factual_error": 15,
    "incomplete_answer": 14,
    "too_vague": 13,
    "wrong_reasoning": 13,
    "indirect_answer": 12,
    "wrong_confidence": 10,
    "missing_constraint": 8,
    "source_distortion": 7,
    "unjustified_relativism": 5,
    "unnatural_persian": 2,
    "format_violation": 1,
}

TASK_TYPE_MIX_ANTI_RELATIVISM: Dict[str, float] = {
    "yes_no": 40,
    "open_qa": 25,
    "explanation": 15,
    "critique": 10,
    "comparison": 5,
    "multiple_choice": 5,
}

SKILL_MIX_ANTI_RELATIVISM: Dict[str, float] = {
    "avoid_unjustified_relativism": 30,
    "direct_answering": 20,
    "calibrated_confidence": 15,
    "reasoning_quality": 12,
    "factual_accuracy": 10,
    "instruction_following": 6,
    "completeness": 4,
    "persian_naturalness": 3,
}

DEFECT_MIX_ANTI_RELATIVISM: Dict[str, float] = {
    "unjustified_relativism": 28,
    "over_neutral_answer": 20,
    "indirect_answer": 16,
    "wrong_confidence": 12,
    "wrong_reasoning": 10,
    "too_vague": 7,
    "incomplete_answer": 4,
    "plausible_factual_error": 3,
}

GENERATION_MODE_MIX_GENERAL: Dict[str, float] = {
    "synthetic_defect": 45,
    "contrastive_pair_generation": 18,
    "teacher_rewrite_student_rejected": 12,
    "yes_no_preference_pair": 10,
    "style_preference_pair": 8,
    "teacher_student": 7,
}

GENERATION_MODE_MIX_ANTI_RELATIVISM: Dict[str, float] = {
    "anti_relativism_pair": 40,
    "yes_no_preference_pair": 25,
    "contrastive_pair_generation": 15,
    "teacher_rewrite_student_rejected": 10,
    "synthetic_defect": 10,
}

DIFFICULTY_MIX_DEFAULT: Dict[str, float] = {
    "easy": 20,
    "medium": 60,
    "hard": 20,
}

STYLE_MIX_DEFAULT: Dict[str, float] = {
    "formal": 45,
    "conversational": 25,
    "academic": 15,
    "technical": 10,
    "concise": 5,
}

AUDIENCE_MIX_DEFAULT: Dict[str, float] = {
    "general_persian_user": 45,
    "educated_non_expert": 25,
    "beginner": 15,
    "advanced_user": 10,
    "expert": 5,
}

FORMAT_MIX_DEFAULT: Dict[str, float] = {
    "short_paragraph": 35,
    "structured_bullets": 25,
    "step_by_step": 15,
    "direct_answer_then_explanation": 15,
    "table_like_comparison": 5,
    "json_or_strict_format": 5,
}

TASK_TYPE_MIX_HIGH_QUALITY_FA: Dict[str, float] = {
    "open_qa": 18,
    "explanation": 18,
    "grounded_qa": 12,
    "comparison": 10,
    "critique": 9,
    "summarization": 9,
    "rewrite_style": 8,
    "yes_no": 6,
    "scenario_advice": 5,
    "extraction": 3,
    "multiple_choice": 2,
}

SKILL_MIX_HIGH_QUALITY_FA: Dict[str, float] = {
    "factual_accuracy": 16,
    "faithfulness_to_source": 14,
    "instruction_following": 13,
    "completeness": 12,
    "reasoning_quality": 10,
    "direct_answering": 9,
    "specificity": 10,
    "persian_naturalness": 4,
    "terminology_accuracy": 4,
    "calibrated_confidence": 3,
    "format_following": 2,
    "avoid_unjustified_relativism": 1,
}

DEFECT_MIX_HIGH_QUALITY_FA: Dict[str, float] = {
    "plausible_factual_error": 13,
    "source_distortion": 12,
    "incomplete_answer": 12,
    "missing_constraint": 10,
    "too_vague": 10,
    "wrong_reasoning": 10,
    "indirect_answer": 8,
    "terminology_error": 6,
    "unnatural_persian": 6,
    "wrong_confidence": 5,
    "format_violation": 4,
    "unhelpful_answer": 3,
    "unjustified_relativism": 1,
}

GENERATION_MODE_MIX_HIGH_QUALITY_FA: Dict[str, float] = {
    "synthetic_defect": 35,
    "contrastive_pair_generation": 25,
    "teacher_rewrite_student_rejected": 12,
    "teacher_student": 10,
    "yes_no_preference_pair": 8,
    "style_preference_pair": 6,
    "multi_choice_preference_pair": 3,
    "anti_relativism_pair": 1,
}

STYLE_MIX_HIGH_QUALITY_FA: Dict[str, float] = {
    "natural_semi_formal": 35,
    "polite_conversational": 20,
    "educational_tutor": 15,
    "formal_professional": 12,
    "technical_precise": 8,
    "academic_explanatory": 5,
    "concise_direct": 3,
    "light_casual": 2,
}

SCENARIO_MIX_DEFAULT: Dict[str, float] = {
    "single_turn_user_assistant": 30,
    "grounded_qa_from_source": 15,
    "teacher_student_explanation": 12,
    "technical_support_or_debugging": 10,
    "comparison_decision_help": 8,
    "critique_and_improve": 8,
    "summarization_and_rewrite": 7,
    "short_multi_turn_chat": 5,
    "expert_consultation": 3,
    "fact_checking_or_correction": 2,
}

SKILL_TO_DEFECT: Dict[str, List[str]] = {
    "factual_accuracy": ["plausible_factual_error"],
    "faithfulness_to_source": ["source_distortion"],
    "instruction_following": ["missing_constraint"],
    "completeness": ["incomplete_answer"],
    "specificity": ["too_vague"],
    "reasoning_quality": ["wrong_reasoning"],
    "direct_answering": ["indirect_answer"],
    "calibrated_confidence": ["wrong_confidence"],
    "avoid_unjustified_relativism": ["unjustified_relativism", "over_neutral_answer"],
    "persian_naturalness": ["unnatural_persian"],
    "format_following": ["format_violation"],
    "terminology_accuracy": ["terminology_error"],
    "helpfulness": ["too_vague", "incomplete_answer"],
}

PERSIAN_LABELS: Dict[str, str] = {
    "open_qa": "پرسش و پاسخ باز",
    "explanation": "توضیح مفهومی",
    "yes_no": "سؤال بله/خیر",
    "comparison": "مقایسه",
    "critique": "نقد و ارزیابی",
    "summarization": "خلاصه‌سازی",
    "scenario_advice": "توصیه در موقعیت خاص",
    "multiple_choice": "چندگزینه‌ای",
    "rewrite_style": "بازنویسی/اصلاح سبک",
    "factual_accuracy": "درستی اطلاعات",
    "instruction_following": "تبعیت از دستور",
    "completeness": "کامل بودن پاسخ",
    "reasoning_quality": "کیفیت استدلال",
    "direct_answering": "پاسخ‌دهی مستقیم",
    "calibrated_confidence": "اطمینان تنظیم‌شده",
    "faithfulness_to_source": "وفاداری به منبع",
    "specificity": "جزئی و مشخص بودن",
    "persian_naturalness": "طبیعی بودن فارسی",
    "format_following": "رعایت فرمت",
    "avoid_unjustified_relativism": "دوری از نسبی‌گرایی بی‌دلیل",
    "plausible_factual_error": "خطای اطلاعاتی قابل‌باور",
    "incomplete_answer": "پاسخ ناقص",
    "too_vague": "کلی‌گویی",
    "wrong_reasoning": "استدلال غلط",
    "indirect_answer": "پاسخ غیرمستقیم",
    "wrong_confidence": "اطمینان غلط",
    "missing_constraint": "رعایت نکردن شرط",
    "source_distortion": "تحریف منبع",
    "unjustified_relativism": "نسبی‌گرایی بی‌دلیل",
    "over_neutral_answer": "خنثی‌گویی بیش از حد",
    "unnatural_persian": "فارسی غیرطبیعی",
    "format_violation": "نقض فرمت",
}


@dataclass
class DPOProfile:
    """English comment: Full weighted distribution profile for DPO dataset construction."""

    name: str
    task_type_mix: Dict[str, float]
    skill_mix: Dict[str, float]
    defect_mix: Dict[str, float]
    generation_mode_mix: Dict[str, float]
    difficulty_mix: Dict[str, float] = field(default_factory=lambda: dict(DIFFICULTY_MIX_DEFAULT))
    style_mix: Dict[str, float] = field(default_factory=lambda: dict(STYLE_MIX_DEFAULT))
    audience_mix: Dict[str, float] = field(default_factory=lambda: dict(AUDIENCE_MIX_DEFAULT))
    format_mix: Dict[str, float] = field(default_factory=lambda: dict(FORMAT_MIX_DEFAULT))
    scenario_mix: Dict[str, float] = field(default_factory=lambda: dict(SCENARIO_MIX_DEFAULT))

    def to_dict(self) -> Dict[str, Any]:
        """English comment: Convert the profile to a JSON-serializable dictionary."""
        return {
            "name": self.name,
            "task_type_mix": self.task_type_mix,
            "skill_mix": self.skill_mix,
            "defect_mix": self.defect_mix,
            "generation_mode_mix": self.generation_mode_mix,
            "difficulty_mix": self.difficulty_mix,
            "style_mix": self.style_mix,
            "audience_mix": self.audience_mix,
            "format_mix": self.format_mix,
            "scenario_mix": self.scenario_mix,
        }


PROFILES: Dict[str, DPOProfile] = {
    "general_persian_dpo": DPOProfile(
        name="general_persian_dpo",
        task_type_mix=dict(TASK_TYPE_MIX_GENERAL),
        skill_mix=dict(SKILL_MIX_GENERAL),
        defect_mix=dict(DEFECT_MIX_GENERAL),
        generation_mode_mix=dict(GENERATION_MODE_MIX_GENERAL),
    ),
    "anti_relativism_persian": DPOProfile(
        name="anti_relativism_persian",
        task_type_mix=dict(TASK_TYPE_MIX_ANTI_RELATIVISM),
        skill_mix=dict(SKILL_MIX_ANTI_RELATIVISM),
        defect_mix=dict(DEFECT_MIX_ANTI_RELATIVISM),
        generation_mode_mix=dict(GENERATION_MODE_MIX_ANTI_RELATIVISM),
    ),
    "high_quality_fa_dpo_v1": DPOProfile(
        name="high_quality_fa_dpo_v1",
        task_type_mix=dict(TASK_TYPE_MIX_HIGH_QUALITY_FA),
        skill_mix=dict(SKILL_MIX_HIGH_QUALITY_FA),
        defect_mix=dict(DEFECT_MIX_HIGH_QUALITY_FA),
        generation_mode_mix=dict(GENERATION_MODE_MIX_HIGH_QUALITY_FA),
        difficulty_mix={"easy": 15, "medium": 60, "hard": 25},
        style_mix=dict(STYLE_MIX_HIGH_QUALITY_FA),
        audience_mix={"general_persian_user": 40, "educated_non_expert": 25, "beginner": 15, "advanced_user": 12, "expert": 8},
        format_mix={"short_paragraph": 30, "structured_bullets": 22, "step_by_step": 18, "direct_answer_then_explanation": 18, "table_like_comparison": 7, "json_or_strict_format": 5},
        scenario_mix=dict(SCENARIO_MIX_DEFAULT),
    ),
}


def normalize_mix(mix: Dict[str, float]) -> Dict[str, float]:
    """English comment: Normalize a weighted dictionary so all positive weights sum to 1.0."""
    clean = {k: float(v) for k, v in mix.items() if v is not None and float(v) > 0}
    total = sum(clean.values())
    if total <= 0:
        return {}
    return {k: v / total for k, v in clean.items()}


def restrict_or_override_mix(
    base_mix: Dict[str, float],
    selected: Optional[List[str]] = None,
    custom_weights: Optional[Dict[str, float]] = None,
    strict_selected: bool = True,
) -> Dict[str, float]:
    """English comment: Apply UI restrictions and optional custom weights to a distribution mix."""
    selected = [x for x in (selected or []) if x]
    custom_weights = {k: v for k, v in (custom_weights or {}).items() if v is not None and float(v) > 0}

    if custom_weights:
        if selected and strict_selected:
            return {k: float(v) for k, v in custom_weights.items() if k in selected}
        return {k: float(v) for k, v in custom_weights.items()}

    if selected:
        if strict_selected:
            return {k: float(base_mix.get(k, 1.0)) for k in selected}
        boosted = dict(base_mix)
        for k in selected:
            boosted[k] = float(boosted.get(k, 1.0)) * 2.5
        return boosted

    return dict(base_mix)


def weighted_choice(mix: Dict[str, float], rng: random.Random) -> str:
    """English comment: Sample one key from a weighted dictionary."""
    if not mix:
        raise ValueError("Cannot sample from an empty mix.")
    items = [(k, float(v)) for k, v in mix.items() if float(v) > 0]
    total = sum(v for _, v in items)
    r = rng.random() * total
    acc = 0.0
    for key, weight in items:
        acc += weight
        if r <= acc:
            return key
    return items[-1][0]


def choose_defect_for_skill(
    skill: str,
    defect_mix: Dict[str, float],
    rng: random.Random,
) -> str:
    """English comment: Prefer a defect compatible with the chosen skill."""
    compatible = SKILL_TO_DEFECT.get(skill, [])
    compatible_mix = {k: defect_mix[k] for k in compatible if k in defect_mix}
    if compatible_mix:
        return weighted_choice(compatible_mix, rng)
    return weighted_choice(defect_mix, rng)


def get_profile(name: str) -> DPOProfile:
    """English comment: Get a named profile, falling back to the general profile."""
    return PROFILES.get(name, PROFILES["general_persian_dpo"])


def profile_catalog() -> Dict[str, Any]:
    """English comment: Return all profile metadata for frontend rendering."""
    return {
        "profiles": {name: profile.to_dict() for name, profile in PROFILES.items()},
        "persian_labels": PERSIAN_LABELS,
        "skill_to_defect": SKILL_TO_DEFECT,
    }
