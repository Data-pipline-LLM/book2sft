"""Pure tracker decisions; callers persist accepted results in one transaction."""

from dataclasses import dataclass


STAGES = ("ocr", "chunker", "sft", "review", "publish")
TERMINAL = {"completed", "failed", "cancelled", "archived", "deleted"}


@dataclass(frozen=True)
class Decision:
    accepted: bool
    next_stage: str | None = None


def decide(
    job: dict,
    event: dict,
    completed: set[str],
    chunk_count: int = 0,
    finished_chunks: int = 0,
) -> Decision:
    """Return the next stage only for a current, newly finished stage."""
    if job["status"] in TERMINAL or event["epoch"] != job["epoch"]:
        return Decision(False)
    stage = event["stage"]
    if stage not in STAGES or event["job_id"] != job["id"] or stage in completed:
        return Decision(False)
    if event["status"] != "completed":
        return Decision(True)
    if stage == "sft" and (chunk_count < 1 or finished_chunks != chunk_count):
        return Decision(False)
    index = STAGES.index(stage)
    if index and STAGES[index - 1] not in completed:
        return Decision(False)
    return Decision(True, STAGES[index + 1] if index + 1 < len(STAGES) else None)
