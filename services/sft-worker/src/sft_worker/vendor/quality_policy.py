"""Fast, deterministic guards for standalone SFT questions.

Used by generation and evaluation; no model requests or network calls.
"""
import re
from typing import Optional

_NORMALIZE_TABLE = str.maketrans({"ي": "ی", "ى": "ی", "ك": "ک", "ۀ": "ه"})
_SOURCE_REFERENCE_RE = re.compile(
    r"(?:بر\s*اساس\s*(?:این\s*)?(?:متن|مطالب|پاراگراف)|"
    r"طبق\s*(?:این\s*)?(?:متن|مطالب)|"
    r"در\s*(?:این|متن\s*فوق|مطالب\s*فوق)\s*(?:بخش|متن|پاراگراف|بحث)|"
    r"(?:در|از)\s*متن\s*(?:فوق|بالا)|"
    r"(?:موجود|آمده|ذکر\s*شده|مطرح\s*شده)\s*در\s*(?:این\s*)?متن|"
    r"(?:مطالب|موارد|مثال\s*ها|نمونه\s*ها)ی?\s*(?:فوق|بالا|مذکور|یادشده)|"
    r"از\s*نظر\s*(?:نویسنده|نگارنده)|به\s*نظر\s*(?:نویسنده|نگارنده)|"
    r"اشکال\s*(?:مورد\s*بحث|مذکور|یادشده)|"
    r"(?:این|آن)\s*(?:اشکال|دیدگاه|استدلال|نظر|پاسخ)\s*(?:مطرح\s*شده|مورد\s*بحث)|"
    r"according\s+to\s+the\s+(?:text|passage|author)|"
    r"in\s+this\s+(?:section|passage)|the\s+(?:above|aforementioned)\s+(?:passage|objection))",
    re.IGNORECASE,
)
_ORDINAL_REASONING_RE = re.compile(
    r"(?:اشکال|اعتراض|پاسخ|برهان|استدلال)\s*(?:اول|دوم|سوم|چهارم|پنجم|نخست)",
    re.IGNORECASE,
)
_GENERIC_TOPICS = {"اشکال", "پاسخ", "برهان", "استدلال", "بحث", "متن", "مطلب", "سؤال", "موضوع", "نظریه", "دیدگاه"}
_ARGUMENT_SOURCE_RE = re.compile(r"(?:برهان|استدلال|اقامه\s+دلیل|مقدمات\s+برهان|"
                                 r"(?:اشکال|اعتراض)\s+(?:اول|دوم|سوم|نخست)|"
                                 r"(?:پاسخ|مقدمه)\s+(?:اول|دوم|سوم)|"
                                 r"argument\s+premise|objection\s+and\s+reply)", re.IGNORECASE)


def normalize(text: str) -> str:
    value = (text or "").translate(_NORMALIZE_TABLE).lower()
    value = re.sub(r"[‌\u200f\u202a-\u202e]", " ", value)
    return re.sub(r"\s+", " ", re.sub(r"[^\w\s]", " ", value)).strip()


def usable_topic(topic: str) -> bool:
    t = normalize(topic)
    words = t.split()
    return len(words) >= 2 and len(t) >= 8 and t not in _GENERIC_TOPICS and not t.startswith(("اشکال اول", "اشکال دوم", "پاسخ اول", "پاسخ دوم"))


def standalone_problem(question: str, response: str = "", topic: str = "", dependency_type: str = "") -> Optional[str]:
    """Return a precise failure code; be conservative to avoid false positives."""
    if _SOURCE_REFERENCE_RE.search(question or ""):
        return "context_dependent_instruction"
    if _SOURCE_REFERENCE_RE.search(response or ""):
        return "context_dependent_response"
    if dependency_type == "argument_chain" and re.search(
        r"(?:مقدمه|دلیل)\s*(?:اول|دوم|سوم|چهارم|پنجم|نخست)", question or ""
    ) and not re.search(r"(?:نتیجه|کل\s*برهان|تمام\s*استدلال|مجموع\s*مقدمات)", question or ""):
        return "orphan_premise_question"
    if _ORDINAL_REASONING_RE.search(question or ""):
        q = normalize(question)
        if usable_topic(topic):
            # Word-boundary-independent because Persian punctuation and ZWNJ vary.
            if normalize(topic) not in q:
                return "missing_explicit_reasoning_topic"
        elif not re.search(r"(?:نظریه|مسئله|مبحث|قانون|اصل|آموزه|theory|problem)\s+\S+", q):
            # Without planner metadata, reject only clearly unanchored ordinals.
            return "unnamed_ordinal_reasoning_reference"
    return None


def is_reasoning_source(text: str, content_type: str = "") -> bool:
    return content_type in {"argumentative_expository", "religious_argumentative"} or bool(_ARGUMENT_SOURCE_RE.search(text or ""))

# An SFT instruction with an absent figure/table is not standalone even when
# its generation context contained the referenced item. This is a *structural*
# training-input check, not a heuristic for selecting cognitive tasks.
_VISUAL_REFERENCE_RE = re.compile(
    r"(?:شکل|جدول|نمودار|تصویر|figure|table|diagram)\s*"
    r"(?:شماره\s*)?[\(\[\s]*[0-9۰-۹٠-٩]+(?:\s*[-– ـ]\s*[0-9۰-۹٠-٩]+)*"
    r"|(?:شکل|جدول|نمودار|تصویر)\s*(?:بالا|زیر|فوق|بعد|قبل)",
    re.IGNORECASE,
)


def missing_visual_reference(instruction: str) -> bool:
    """Detect references to unattached numbered visuals in text-only SFT input."""
    return bool(_VISUAL_REFERENCE_RE.search(instruction or ''))
