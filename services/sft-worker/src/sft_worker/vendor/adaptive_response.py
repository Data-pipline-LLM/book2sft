"""Domain-neutral, LLM-driven response planning for source-grounded SFT.

The planner decides presentation, not truth. The evidence plan remains binding.
"""
import json
import re
from typing import Any, Dict, Optional


def _json_object(raw: str) -> Optional[dict]:
    raw = (raw or '').strip()
    if raw.startswith('```'):
        raw = re.sub(r'^```(?:json)?\s*|\s*```$', '', raw, flags=re.I)
    start, end = raw.find('{'), raw.rfind('}')
    if start < 0 or end <= start:
        return None
    try:
        value = json.loads(raw[start:end + 1])
        return value if isinstance(value, dict) else None
    except (ValueError, TypeError):
        return None


def _clean(value: Any, limit: int = 360) -> str:
    return re.sub(r'\s+', ' ', value).strip()[:limit] if isinstance(value, str) else ''


class AdaptiveResponsePlanner:
    """Ask the LLM how to present a verified semantic target.

    No book-name lookups, discipline classifiers, response templates, or word quotas.
    The source evidence and task label are constraints; they are not for rewriting.
    """

    @staticmethod
    def fallback() -> Dict[str, Any]:
        return {
            'depth_rationale': 'Cover every required source-backed point; avoid padding.',
            'organization': 'Use the clearest natural structure for the requested task.',
            'voice': 'Clear, accurate, and appropriate to the source.',
            'essential_elements': [],
            'question_scope': 'Ask only what the selected task and verified evidence can fully support.',
            'explanation_flow': 'Answer the question, then explain all necessary source-supported connections in their actual order.',
            'formatting': 'Use prose, bullets, or a table only when it improves clarity.',
            'provenance': 'safe_fallback',
        }

    def plan(self, model: Any, *, task: Any, target: Any, anchor_text: str,
             source_context: str, max_tokens: int = 420) -> Dict[str, Any]:
        if model is None:
            return self.fallback()
        steps = list(getattr(target, 'answer_plan', None) or [])
        coverage = '\n'.join(
            f'- [{"REQUIRED" if s.get("required", True) else "OPTIONAL"}] '
            f'{s.get("role", "evidence")}: {s.get("evidence", "")}'
            for s in steps[:10]
        )
        prompt = f'''You are designing the presentation of ONE accurate educational answer.
Do NOT write the answer or alter the question's skill or required evidence.
Design an EVIDENCE-ORDERED explanation flow AND a question scope that makes the
relevant SOURCE-SUPPORTED relationships worth explaining, plus an appropriate
response depth, voice, organization and layout based ONLY on
this actual content, requested task, and evidence complexity. Do not classify or
privilege any school subject, book title, or discipline. A short answer is fine
when sufficient; a developed answer is warranted when multiple distinct supported
points, reasoning dependencies or conditions must be connected to answer well.
For explanation, analysis and justified applications, favor an instruction that
actually asks for those supported relationships instead of a shallow definition.
For a truly atomic fact or extraction task, preserve the narrow question; do not
create compound questions merely to increase length.
Choose whether a short, informative opening clarifies the question; it may also
be better to answer immediately. Order all source-supported steps of an argument
without losing attribution, qualifiers or a rebuttal. Never convert descriptive
text into a fabricated formal proof. Avoid rote headings, fixed word counts,
filler, and formulaic commercial tone.
For inferential content preserve ordered dependencies, limitations, attribution,
objections AND replies when attested; for procedures preserve executable order.
Never invent factual claims, examples, benefits or links to fill space.

TASK: {getattr(task, 'value', task)}
SEMANTIC TARGET: {getattr(target, 'summary', '')}
TOPIC: {getattr(target, 'topic', '')}
VERIFIED COVERAGE:
{coverage}
ANCHOR EXCERPT:
{anchor_text[:2300]}
ADDITIONAL SOURCE CONTEXT (only supports the anchor):
{source_context[:1500]}

Return ONLY a JSON object with string fields depth_rationale, organization,
voice, formatting, question_scope (how to phrase the ONE source-answerable
instruction; do not add a new claim), explanation_flow (a short description
of how to connect the ACTUAL ordered evidence, not a new scientific claim),
and an array essential_elements
(0-6 short descriptions).
Every essential element must be grounded in the VERIFIED COVERAGE; never
include a newly inferred claim. Do not put a target word count in any field.'''
        try:
            raw = model.generate(prompt, temperature=0.15, max_tokens=max_tokens)
            payload = _json_object(raw)
            if not payload or not all(_clean(payload.get(k)) for k in
                                      ('depth_rationale', 'organization', 'voice', 'formatting')):
                return self.fallback()
            elements = payload.get('essential_elements', [])
            if not isinstance(elements, list):
                elements = []
            return {
                'depth_rationale': _clean(payload['depth_rationale']),
                'organization': _clean(payload['organization']),
                'voice': _clean(payload['voice']),
                'formatting': _clean(payload['formatting']),
                'question_scope': _clean(payload.get('question_scope', '')) or self.fallback()['question_scope'],
                'explanation_flow': _clean(payload.get('explanation_flow', '')) or self.fallback()['explanation_flow'],
                # Descriptions guide presentation, never supersede verified evidence.
                'essential_elements': [_clean(x, 180) for x in elements[:6] if _clean(x)],
                'provenance': 'llm',
            }
        except Exception:
            return self.fallback()

    @staticmethod
    def instructions(plan: Dict[str, Any]) -> str:
        parts = [
            'LLM-SELECTED RESPONSE PRESENTATION (subordinate to source evidence):',
            f'- Depth choice: {plan["depth_rationale"]}',
            f'- Organization: {plan["organization"]}',
            f'- Voice: {plan["voice"]}',
            f'- Formatting: {plan["formatting"]}',
        ]
        if plan.get('question_scope'):
            parts.append('- Source-answerable question scope: ' + str(plan['question_scope']))
        if plan.get('explanation_flow'):
            parts.append('- Evidence-ordered explanation flow: ' + str(plan['explanation_flow']))
        if plan.get('essential_elements'):
            parts.append('- Presentation priorities: ' + '; '.join(plan['essential_elements']))
        parts.append('These are presentation preferences, NOT new source facts. '
                     'Ignore any preference that conflicts with the verified evidence or task.')
        return '\n'.join(parts)
