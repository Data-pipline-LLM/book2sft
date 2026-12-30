# English comments only.

from __future__ import annotations

import re
from typing import Optional

PERSIAN_CHAR_RE = re.compile(r"[\u0600-\u06FF]")
LATIN_CHAR_RE = re.compile(r"[A-Za-z]")

PERSIAN_LANGUAGE_CODES = {"fa", "fa-ir", "farsi", "persian", "فارسی"}


def is_persian_language_code(language: Optional[str]) -> bool:
    """English comment: Return True if the provided language code/name means Persian."""
    if not language:
        return False
    return language.strip().lower() in PERSIAN_LANGUAGE_CODES


def persian_ratio(text: Optional[str]) -> float:
    """English comment: Estimate how much of a text is Persian based on alphabetic characters."""
    if not text:
        return 0.0
    persian = len(PERSIAN_CHAR_RE.findall(text))
    latin = len(LATIN_CHAR_RE.findall(text))
    total = persian + latin
    if total <= 0:
        return 0.0
    return persian / total


def looks_persian(text: Optional[str], threshold: float = 0.35) -> bool:
    """English comment: Detect whether text looks Persian enough to skip translation."""
    return persian_ratio(text) >= threshold


def should_skip_translation(
    source_language: Optional[str],
    target_language: Optional[str],
    sample_text: Optional[str] = None,
) -> bool:
    """English comment: Decide whether translation and translation evaluation should be skipped."""
    if source_language and target_language and source_language.strip().lower() == target_language.strip().lower():
        return True
    if is_persian_language_code(source_language) and is_persian_language_code(target_language):
        return True
    if is_persian_language_code(target_language) and looks_persian(sample_text):
        return True
    return False
