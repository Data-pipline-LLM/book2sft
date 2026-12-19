"""Conservative, deterministic SFT task-fidelity guards.

These checks catch common task-label drift without trying to prove semantic
correctness or replacing the existing groundedness / LLM quality judges.
No external model calls. The philosophical reasoning chain remains protected by
SemanticTargetPlanner, source-verified answer_plan and standalone_problem.
"""
import re
from typing import Optional


def _matches(regex: str, text: str) -> bool:
    return bool(re.search(regex, text or "", flags=re.IGNORECASE))


_SUMMARY = r"(?:خلاصه|چکیده|جمع\s*بندی|نکات\s*اصلی|نکات\s*کلیدی|فشرده|summari[sz]|synopsis|brief\s+summary)"
_COMPARISON = r"(?:تفاوت|مقایس|شباهت|فرق|تمایز|در\s*مقابل|قیاس|compare|contrast|difference|versus|\bvs\b)"
_ANALYSIS = r"(?:چرا|چگونه.*(?:نتیجه|علت|دلیل|موجب|منجر)|استدلال|برهان|تحلیل|علت|دلیل|منطق|مبنای|اشکال|اعتراض|استنتاج|پیامد|ارزیابی|why|reason|analy[sz]|infer|premise|argument|objection)"
_HOWTO_QUESTION = r"(?:چگونه|چطور|به\s*چه\s*صورت|مراحل|گام\s*ها?|روش\s*انجام|نحوه\s*انجام|دستورالعمل|how\s+to|steps|procedure)"
_HOWTO_RESPONSE = r"(?:ابتدا|نخست|سپس|بعد\s*از|در\s*مرحله|گام\s*(?:اول|دوم|سوم|\d+)|مرحله\s*(?:اول|دوم|سوم|\d+)|\bfirst\b|\bthen\b|\bnext\b|(?:^|\n)\s*[۱-۹1-9]\s*[)\.\-])"
# A source-use signal is only a heuristic, not permission to invent a case.
_APPLIED_QUESTION = r"(?:فرض\s*کن|اگر\b|در\s*صورتی\s*که|هنگامی\s*که|در\s*شرایط|در\s*موقعیت|برای\s*حل|برای\s*انجام|برای\s*دستیابی|برای\s*رفع|کدام\s*(?:روش|راهکار|ابزار|اصل).*?(?:مناسب|انتخاب|کاربرد)|با\s*استفاده\s*از.*?(?:چگونه|چطور|چه\s*راه)|(?:چه|چگونه).*?به\s*کار\s*بریم|suppose|given\s+(?:a|the)\s+case|if\b|how\s+would\s+you\s+apply|which\s+approach.*?choose)"
# Detect an application question that is simply a procedural request.
_PURE_PROCEDURE = r"^(?:مراحل|نحوه|چگونه|چطور|روش)\s+(?:نصب|راه\s*اندازی|حذف|ساخت|استفاده|فعال\s*سازی|ایجاد|باز\s*کردن|تغییر|درج|اتصال|اجرای)"


def task_fidelity_problem(task: str, instruction: str, response: str, source_text: str = "") -> Optional[str]:
    """Reject clear task-type mismatches, never a mere absence of stylistic flourish.

    Source factuality/causality still requires separate evidence verification.
    Philosophy QA/explanations are deliberately left unchanged.
    """
    task = str(task or "").lower()
    q = (instruction or "").strip()
    a = (response or "").strip()

    if task == "summarization":
        if not _matches(_SUMMARY, q):
            return "task_fidelity_summary_not_requested"
    elif task == "comparison":
        if not _matches(_COMPARISON, q):
            return "task_fidelity_comparison_not_requested"
    elif task == "analysis":
        if not _matches(_ANALYSIS, q):
            return "task_fidelity_analysis_not_requested"
    elif task == "how_to":
        if not _matches(_HOWTO_QUESTION, q):
            return "task_fidelity_procedure_not_requested"
        if not _matches(_HOWTO_RESPONSE, a):
            return "task_fidelity_no_ordered_steps"
    elif task == "application":
        if not _matches(_APPLIED_QUESTION, q):
            return "task_fidelity_missing_concrete_application"
        if _matches(_PURE_PROCEDURE, q) and not _matches(r"(?:اگر|فرض\s*کن|شرایط|موقعیت|برای\s*حل)", q):
            return "task_fidelity_application_is_how_to"
    return None
