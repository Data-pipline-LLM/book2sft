"""Versioned, evidence-oriented SFT question difficulty (not answer quality).

Both Planner and final evaluator use the same ordinal rubric. Python computes
the 1..10 score; a model's proposed total is never trusted as the final score.
"""
import os
from collections import Counter

RUBRIC_VERSION = "cognitive-demand-v1"
DIMENSIONS = {"reasoning": 3, "integration": 3, "constraints": 2, "abstraction": 1}

RUBRIC = """DIFFICULTY RUBRIC (cognitive demand, NOT quality, answer length or writing style):
Reference learner: an educated Persian reader with basic domain vocabulary.
Judge the minimum cognitive work genuinely necessary to answer the question
correctly under its ACTUAL supplied-input contract. A question may be simple
even when the source is philosophical or technical.
- reasoning 0=direct recall/lookup/literal extraction; 1=explain or organize an
  explicit relation/meaning; 2=nontrivial analysis, comparison, or a warranted
  inference; 3=multi-step reasoning, proof evaluation, or substantive synthesis.
- integration 0=one independent fact; 1=two linked distinct facts;
  2=several necessary facts/relations; 3=multiple interdependent arguments,
  contrasting positions or evidence chains. Do not count duplicate quotes,
  optional detail or verbosity as integration.
- constraints 0=no operative condition; 1=one necessary condition, exception,
  perspective or scope restriction; 2=multiple interacting conditions,
  exceptions, or cases that must be jointly resolved. Format is not a constraint.
- abstraction 0=concrete/directly expressed concepts; 1=reasoning about
  indispensable abstract interrelations, not merely mentioning difficult terms.
Score = 1 + reasoning + integration + constraints + abstraction (integer 1..10).
Anchor examples: name an explicit fact = 1; explain one explicit concept = 2-3;
compare two related ideas with one meaningful distinction = 4-5; integrate
several premises/conditions = 6-7; resolve competing arguments/constraints with
multi-step reasoning = 8-9; 10 requires ALL four maxima and should be rare.
A hard question is not an ambiguous, unsupported, obscure-trivia, verbose or
artificially complicated question. Do not assume task labels determine scores.
Return "difficulty": {"score": integer, "reasoning": integer, "integration": integer,
"constraints": integer, "abstraction": integer, "rationale": "one compact explanation
of the actual required cognitive work; no private reasoning trace"}.
"""

def enabled():
    return os.getenv("SFT_DIFFICULTY_ENABLED", "1").strip().lower() not in {"0", "false", "off", "no"}


def planning_guidance():
    if not enabled():
        return ""
    return RUBRIC + """
For EACH independently supported target, include difficulty at the same level
as task and question_blueprint. Plan a natural spread of cognitive demand
when the source genuinely allows it. Prefer missing difficulty bands among
distinct supported targets, including in coverage passes. Never force quotas,
invent premises, simplify an indivisible argument or create duplicate questions
to obtain a higher/lower score. If the source only supports easy questions,
return easy questions. The score is a planning hypothesis, not a verified label.
"""


def band(score):
    if type(score) is not int or not 1 <= score <= 10:
        return "unrated"
    if score <= 3:
        return "easy"
    if score <= 6:
        return "medium"
    if score <= 8:
        return "hard"
    return "expert"


def parse_rating(value, stage):
    """Fail closed for the label, not the underlying accepted SFT item."""
    if not isinstance(value, dict):
        return None
    parts = {}
    for key, maximum in DIMENSIONS.items():
        n = value.get(key)
        if type(n) is not int or not 0 <= n <= maximum:
            return None
        parts[key] = n
    # Literal lookup cannot require an inference over interdependent arguments
    # or indispensable abstract interrelations. Reject internally incoherent
    # ratings instead of silently turning them into a made-up score.
    if parts["reasoning"] == 0 and (parts["integration"] == 3 or parts["abstraction"] == 1):
        return None
    rationale = value.get("rationale")
    if not isinstance(rationale, str) or not rationale.strip():
        return None
    score = 1 + sum(parts.values())
    result = {"score": score, "band": band(score), "components": parts,
              "rationale": rationale.strip()[:500], "rubric_version": RUBRIC_VERSION,
              "stage": stage}
    reported = value.get("score")
    if type(reported) is int and 1 <= reported <= 10:
        result["reported_score"] = reported
        result["score_corrected"] = reported != score
    return result


def generation_guidance(plan):
    if not enabled() or not isinstance(plan, dict):
        return ""
    return ("PLANNED COGNITIVE DEMAND: " + str(plan.get("score")) + "/10. "
            + "Required operations: " + str(plan.get("rationale", ""))[:500] +
            ". Word the question so it genuinely requires these SOURCE-SUPPORTED "
            "operations. Never add unsupported difficulty or use artificial wording. "
            "Do not write the difficulty label/score in the question or answer.")


def hide_difficulty(value):
    """Do not anchor the final evaluator on the Planner's numeric estimate."""
    if isinstance(value, dict):
        return {k: hide_difficulty(v) for k, v in value.items()
                if "difficulty" not in str(k).lower()}
    if isinstance(value, list):
        return [hide_difficulty(v) for v in value]
    return value


def final_label(item):
    """Only final evaluator ratings may be used for selection or export."""
    raw = item.get("difficulty") if isinstance(item, dict) else None
    if not isinstance(raw, dict) or raw.get("stage") != "final_evaluator" or raw.get("rubric_version") != RUBRIC_VERSION:
        return None
    parts = raw.get("components")
    if not isinstance(parts, dict):
        return None
    parsed = parse_rating({**parts, "score": raw.get("reported_score", raw.get("score")),
                           "rationale": raw.get("rationale")}, "final_evaluator")
    if not parsed or type(raw.get("score")) is not int or parsed["score"] != raw.get("score"):
        return None
    return parsed


def distribution(items):
    counts = Counter()
    for item in items:
        rating = final_label(item)
        counts[str(rating["score"]) if rating else "unrated"] += 1
    return dict(counts)
