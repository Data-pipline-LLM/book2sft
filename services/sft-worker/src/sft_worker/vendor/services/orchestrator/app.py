# English comments only.
import os
from difficulty_policy import enabled as difficulty_enabled, final_label, distribution
import time
import asyncio
import logging
import random
import re
import json
from difflib import SequenceMatcher
from functools import lru_cache
from typing import Any, Dict, List, Literal, Optional

import httpx
from fastapi import FastAPI, HTTPException, Query, Request
from pydantic import BaseModel, Field

from dpo_language import should_skip_translation
from dpo_profiles import (
    PERSIAN_LABELS,
    choose_defect_for_skill,
    get_profile,
    normalize_mix,
    profile_catalog,
    restrict_or_override_mix,
    weighted_choice,
)

# Setup logging to see what's happening
logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

app = FastAPI(
    title="Data Construction Pipeline Orchestrator API",
    version="3.4.0-sft-longform-c64",
)
from services.ops_control import RequestControl, install_routes
_ops_control = RequestControl()
install_routes(app, _ops_control)
from services.ops_telemetry import configure as configure_tracing, span as trace_span, propagation_headers, correlation
configure_tracing('sft-orchestrator')


# ------------------------------------------------------------------
# Service URLs
# ------------------------------------------------------------------
def service_url(env_name: str, default: str) -> str:
    return os.getenv(env_name, default).rstrip("/")


INSTRUCTION_ASSESSMENT_URL = service_url(
    "INSTRUCTION_ASSESSMENT_URL",
    "http://instruction-value-assessment:8000",
)

GENERATE_INSTRUCTION_URL = service_url(
    "GENERATE_INSTRUCTION_URL",
    "http://generate-instruction:8000",
)

TRANSLATION_VALUE_ASSESSMENT_URL = service_url(
    "TRANSLATION_VALUE_ASSESSMENT_URL",
    "http://translation-value-assessment:8000",
)

TRANSLATION_URL = service_url(
    "TRANSLATION_URL",
    "http://translation:8000",
)

TRANSLATION_EVALUATION_URL = service_url(
    "TRANSLATION_EVALUATION_URL",
    "http://translation-evaluation:8000",
)

DPO_VALUE_ASSESSMENT_URL = service_url(
    "DPO_VALUE_ASSESSMENT_URL",
    "http://dpo-value-assessment:8000",
)

GENERATE_DPO_URL = service_url(
    "GENERATE_DPO_URL",
    "http://generate-dpo:8000",
)


# ------------------------------------------------------------------
# Models
# ------------------------------------------------------------------
class DPOSourceItem(BaseModel):
    """English comment: One source item for DPO dataset construction."""
    sample_id: str = "sample_0000"
    source_type: str = "auto"
    text: Optional[str] = None
    instruction: Optional[str] = None
    response: Optional[str] = None
    input: Optional[str] = None
    metadata: Dict[str, Any] = Field(default_factory=dict)


class RunRequest(BaseModel):
    mode: Literal["translation", "instruction", "dpo", "dpo_dataset"]
    items: List[Dict[str, Any]] = Field(default_factory=list)
    text: str = ""
    chunk_id: str = "chunk_0000"
    source_file: str = "api_input"
    source_language: str = "en"
    target_language: str = "fa"
    domain: str = "general"
    style: Optional[str] = None
    revision_rounds: int = Field(default=0, ge=0, le=5)
    num_variations_per_task: int = Field(default=1, ge=1, le=5)
    max_pairs: Optional[int] = Field(default=None, ge=1, le=50)
    pair_concurrency: int = Field(default=5, ge=1, le=64)
    metadata: Dict[str, Any] = Field(default_factory=dict)

    # SFT context controls. The anchor chunk is always req.text. Optional
    # neighboring chunks are supporting context only and must never become an
    # independent target unless the anchor itself supports that target.
    previous_chunk: Optional[Dict[str, Any]] = None
    next_chunk: Optional[Dict[str, Any]] = None
    enable_context_expansion: bool = True
    context_max_chars: int = Field(default=6500, ge=1000, le=12000)
    context_neighbor_max_chars: int = Field(default=2600, ge=0, le=6000)
    standalone_sft: bool = True

    # DPO fields
    dpo_source_type: str = "auto"
    instruction: Optional[str] = None
    response: Optional[str] = None
    input: Optional[str] = None
    dpo_n_pairs: Optional[int] = Field(default=None, ge=1, le=10)
    include_dpo_raw_model_output: bool = False

    # Dataset-level DPO builder controls
    dpo_profile: str = "high_quality_fa_dpo_v1"
    target_accepted_pairs: int = Field(default=10, ge=1, le=100000)
    oversampling_factor: float = Field(default=1.5, ge=1.0, le=5.0)
    random_seed: int = 42
    return_pairs_limit: int = Field(default=200, ge=0, le=5000)
    strict_selected_tags: bool = True

    dpo_sources: List[DPOSourceItem] = Field(default_factory=list)

    # UI restrictions
    selected_task_types: List[str] = Field(default_factory=list)
    selected_skills: List[str] = Field(default_factory=list)
    selected_defects: List[str] = Field(default_factory=list)
    selected_generation_modes: List[str] = Field(default_factory=list)
    selected_difficulties: List[str] = Field(default_factory=list)
    selected_styles: List[str] = Field(default_factory=list)
    selected_audiences: List[str] = Field(default_factory=list)
    selected_formats: List[str] = Field(default_factory=list)
    selected_scenarios: List[str] = Field(default_factory=list)
    enable_quota_aware_sampling: bool = True
    pair_budget_mode: Literal["auto_by_planner", "force_target_exact"] = "auto_by_planner"

    # Advanced custom weights
    task_type_weights: Dict[str, float] = Field(default_factory=dict)
    skill_weights: Dict[str, float] = Field(default_factory=dict)
    defect_weights: Dict[str, float] = Field(default_factory=dict)
    generation_mode_weights: Dict[str, float] = Field(default_factory=dict)
    difficulty_weights: Dict[str, float] = Field(default_factory=dict)
    style_weights: Dict[str, float] = Field(default_factory=dict)
    audience_weights: Dict[str, float] = Field(default_factory=dict)
    format_weights: Dict[str, float] = Field(default_factory=dict)
    scenario_weights: Dict[str, float] = Field(default_factory=dict)

    # Global hints
    tone_style: Optional[str] = None
    audience: Optional[str] = None
    output_format: Optional[str] = None
    answer_directness: str = "direct"
    confidence_policy: str = "calibrated"
    dpo_tags: List[str] = Field(default_factory=list)

    # Optional teacher/student candidates
    dpo_teacher_response: Optional[str] = None
    dpo_student_response: Optional[str] = None


class InstructionBookSelectionRequest(BaseModel):
    """Book-level SFT selection over the complete quality-passed candidate pool."""
    book_id: str = "book"
    pairs: List[Dict[str, Any]] = Field(default_factory=list)
    max_pairs: int = Field(default=100000, ge=1, le=100000)
    max_per_concept: int = Field(default=2, ge=1, le=20)



# ------------------------------------------------------------------
# Helpers
# ------------------------------------------------------------------
async def post_json(
    client: httpx.AsyncClient,
    url: str,
    payload: Dict[str, Any],
) -> Dict[str, Any]:
    logger.info(f"POST {url} with payload keys: {list(payload.keys())}")
    try:
        response = await client.post(url, json=payload)
        if response.status_code >= 400:
            logger.error(f"HTTP {response.status_code} from {url}: {response.text[:200]}")
            raise HTTPException(
                status_code=response.status_code,
                detail={
                    "url": url,
                    "status_code": response.status_code,
                    "body": response.text[:500],
                },
            )
        return response.json()
    except httpx.TimeoutException as e:
        logger.error(f"TIMEOUT calling {url}: {e}")
        raise HTTPException(status_code=504, detail=f"Timeout calling {url}")
    except Exception as e:
        logger.error(f"ERROR calling {url}: {type(e).__name__}: {e}")
        raise


def elapsed_sec(start_time: float) -> float:
    return round(time.perf_counter() - start_time, 3)


def validate_openorca_item(item: Dict[str, Any], idx: int) -> None:
    required = ["id", "question", "response"]
    missing = [f for f in required if not item.get(f)]
    if missing:
        raise HTTPException(
            status_code=400,
            detail={
                "error": "Invalid OpenOrca format",
                "item_index": idx,
                "missing_fields": missing,
                "expected_format": {
                    "id": "string",
                    "system_prompt": "string (optional)",
                    "question": "string",
                    "response": "string"
                },
                "received_keys": list(item.keys()),
                "hint": "Convert your data to OpenOrca format before sending. "
                        "For Alpaca/ShareGPT: map 'instruction'->'question', 'output'->'response', 'input'->prepend to question."
            }
        )


# ------------------------------------------------------------------
# Translation Branch (GitHub v3.0.1 — items-based with revision loops)
# ------------------------------------------------------------------
async def run_translation_branch(
    client: httpx.AsyncClient,
    req: RunRequest,
) -> Dict[str, Any]:
    total_start = time.perf_counter()
    timings: Dict[str, Any] = {}

    items = req.items
    if not items:
        raise HTTPException(
            status_code=400,
            detail="Translation mode requires 'items' array in OpenOrca format."
        )

    for i, item in enumerate(items):
        validate_openorca_item(item, i)

    concurrency = req.pair_concurrency
    logger.info(f"Starting translation of {len(items)} items with concurrency={concurrency}, revision_rounds={req.revision_rounds}")

    all_results: List[Dict[str, Any]] = []
    
    for chunk_start in range(0, len(items), concurrency):
        chunk_end = min(chunk_start + concurrency, len(items))
        chunk = items[chunk_start:chunk_end]
        
        logger.info(f"Processing chunk {chunk_start}-{chunk_end-1} of {len(items)}")
        
        chunk_tasks = []
        for offset, item in enumerate(chunk):
            global_idx = chunk_start + offset
            chunk_tasks.append(_process_one_item(client, item, global_idx, req))
        
        try:
            chunk_results = await asyncio.wait_for(
                asyncio.gather(*chunk_tasks, return_exceptions=True),
                timeout=600  # 10 minutes per chunk
            )
        except asyncio.TimeoutError:
            logger.error(f"Chunk {chunk_start}-{chunk_end-1} timed out after 600s")
            raise HTTPException(status_code=504, detail=f"Chunk timed out at items {chunk_start}-{chunk_end-1}")
        
        for i, res in enumerate(chunk_results):
            if isinstance(res, Exception):
                logger.error(f"Item {chunk_start + i} failed: {res}")
                all_results.append({
                    "id": items[chunk_start + i].get("id", f"error_{chunk_start + i}"),
                    "original_idx": chunk_start + i,
                    "error": str(res),
                    "final_decision": "reject",
                })
            else:
                all_results.append(res)
    
    all_results.sort(key=lambda x: x.get("original_idx", 0))
    
    valid_results = [r for r in all_results if "error" not in r]
    accept_count = sum(1 for r in valid_results if r.get("final_decision") == "accept")

    timings["total_sec"] = elapsed_sec(total_start)
    timings["items_count"] = len(items)
    timings["concurrency"] = concurrency
    timings["revision_rounds"] = req.revision_rounds
    timings["errors"] = len(all_results) - len(valid_results)

    return {
        "mode": "translation",
        "final_decision": "accept" if accept_count > 0 else "reject",
        "items": all_results,
        "accepted_count": accept_count,
        "rejected_count": len(valid_results) - accept_count,
        "error_count": len(all_results) - len(valid_results),
        "timings": timings,
    }


async def _process_one_item(
    client: httpx.AsyncClient,
    item: Dict[str, Any],
    idx: int,
    req: RunRequest,
) -> Dict[str, Any]:
    item_start = time.perf_counter()
    item_timings: Dict[str, Any] = {}
    item_id = item.get("id", f"item_{idx}")
    
    logger.info(f"[{item_id}] Starting translation")

    # 1. Translate
    t_start = time.perf_counter()
    try:
        translation_res = await post_json(
            client,
            f"{TRANSLATION_URL}/translate",
            {"item": item, "metadata": req.metadata},
        )
    except Exception as e:
        logger.error(f"[{item_id}] Translation failed: {e}")
        raise
    item_timings["translation_sec"] = elapsed_sec(t_start)
    logger.info(f"[{item_id}] Translation done in {item_timings['translation_sec']}s")

    persian_item = translation_res["translated_item"]

    # 2. Evaluate
    e_start = time.perf_counter()
    try:
        eval_res = await post_json(
            client,
            f"{TRANSLATION_EVALUATION_URL}/evaluate",
            {
                "mode": "translation",
                "id": item_id,
                "english": {
                    "system_prompt": item.get("system_prompt", ""),
                    "question": item.get("question", ""),
                    "response": item.get("response", ""),
                },
                "persian": {
                    "system_prompt": persian_item.get("system_prompt", ""),
                    "question": persian_item.get("question", ""),
                    "response": persian_item.get("response", ""),
                },
                "subject_category": persian_item.get("subject_category", "General Knowledge"),
                "task_category": persian_item.get("task_category", "Question Answering"),
            },
        )
    except Exception as e:
        logger.error(f"[{item_id}] Evaluation failed: {e}")
        raise
    item_timings["evaluation_sec"] = elapsed_sec(e_start)
    logger.info(f"[{item_id}] Evaluation done in {item_timings['evaluation_sec']}s")

    # 3. Revision loop
    current_persian = persian_item
    current_eval = eval_res
    revision_history: List[Dict[str, Any]] = []

    for round_idx in range(req.revision_rounds):
        if current_eval.get("final_decision") != "reject":
            logger.info(f"[{item_id}] No revision needed, decision={current_eval.get('final_decision')}")
            break

        logger.info(f"[{item_id}] Starting revision round {round_idx + 1}")
        r_start = time.perf_counter()
        revision_res = await post_json(
            client,
            f"{TRANSLATION_URL}/translate",
            {
                "item": item,
                "revision_feedback": {
                    "final_score": current_eval.get("final_score"),
                    "llm_summary": current_eval.get("llm_summary"),
                    "llm_error_tags": current_eval.get("llm_error_tags", []),
                },
                "metadata": req.metadata,
            },
        )
        r_trans_sec = elapsed_sec(r_start)
        current_persian = revision_res["translated_item"]

        e2_start = time.perf_counter()
        current_eval = await post_json(
            client,
            f"{TRANSLATION_EVALUATION_URL}/evaluate",
            {
                "mode": "translation",
                "id": item_id,
                "english": {
                    "system_prompt": item.get("system_prompt", ""),
                    "question": item.get("question", ""),
                    "response": item.get("response", ""),
                },
                "persian": {
                    "system_prompt": current_persian.get("system_prompt", ""),
                    "question": current_persian.get("question", ""),
                    "response": current_persian.get("response", ""),
                },
                "subject_category": current_persian.get("subject_category", "General Knowledge"),
                "task_category": current_persian.get("task_category", "Question Answering"),
            },
        )
        r_eval_sec = elapsed_sec(e2_start)

        revision_history.append({
            "round": round_idx + 1,
            "persian": current_persian,
            "evaluation": current_eval,
            "timings": {
                "revision_translation_sec": r_trans_sec,
                "revision_evaluation_sec": r_eval_sec,
            }
        })

    item_timings["total_sec"] = elapsed_sec(item_start)
    logger.info(f"[{item_id}] Complete. Decision={current_eval.get('final_decision')}, Score={current_eval.get('final_score')}")

    return {
        "id": item_id,
        "original_idx": idx,
        "subject_category": current_persian.get("subject_category", "General Knowledge"),
        "task_category": current_persian.get("task_category", "Question Answering"),
        "mode": "translation",
        "english": {
            "system_prompt": item.get("system_prompt", ""),
            "question": item.get("question", ""),
            "response": item.get("response", ""),
        },
        "persian": {
            "system_prompt": current_persian.get("system_prompt", ""),
            "question": current_persian.get("question", ""),
            "response": current_persian.get("response", ""),
        },
        "llm_scores": current_eval.get("llm_scores", {}),
        "llm_summary": current_eval.get("llm_summary", ""),
        "llm_error_tags": current_eval.get("llm_error_tags", []),
        "llm_weighted_score": current_eval.get("llm_weighted_score", 0.0),
        "final_score": current_eval.get("final_score", 0.0),
        "final_decision": current_eval.get("final_decision", "reject"),
        "revision_history": revision_history,
        "timings": item_timings,
    }


# ------------------------------------------------------------------
# Instruction Branch (GitHub v3.0.1 — with chunking and error handling)
# ------------------------------------------------------------------
def _instruction_diversity_signature(item: Dict[str, Any]) -> Dict[str, Any]:
    source_pair = item.get("source_pair", {}) or {}
    metadata = source_pair.get("metadata", {}) or {}
    attrs = metadata.get("diversity_attrs", {}) or {}
    profile = metadata.get("content_profile", {}) or {}
    return {
        "task": source_pair.get("task_type") or item.get("task_category") or "unknown",
        "format": attrs.get("format", "unknown"),
        "persona": attrs.get("persona", "unknown"),
        "constraints": tuple(sorted(attrs.get("constraints", []) or [])),
        "content_type": profile.get("content_type", "unknown"),
    }


_PERSIAN_NORMALIZE_TABLE = str.maketrans({
    "ي": "ی", "ى": "ی", "ك": "ک", "ة": "ه", "ۀ": "ه",
    "ؤ": "و", "إ": "ا", "أ": "ا", "ٱ": "ا",
})

# ------------------------------------------------------------------
# SFT context assembly
# ------------------------------------------------------------------
def _chunk_text_value(chunk: Optional[Dict[str, Any]]) -> str:
    if not isinstance(chunk, dict):
        return ""
    return str(chunk.get("text") or chunk.get("content") or "").strip()


def _chunk_id_value(chunk: Optional[Dict[str, Any]]) -> str:
    if not isinstance(chunk, dict):
        return ""
    return str(chunk.get("id") or chunk.get("chunk_id") or "").strip()


def _chunk_doc_value(chunk: Optional[Dict[str, Any]]) -> str:
    if not isinstance(chunk, dict):
        return ""
    return str(chunk.get("doc") or chunk.get("source_file") or "").strip()


def _same_source_neighbor(anchor_doc: str, neighbor: Optional[Dict[str, Any]]) -> bool:
    if not neighbor:
        return False
    neighbor_doc = _chunk_doc_value(neighbor)
    return not anchor_doc or not neighbor_doc or anchor_doc == neighbor_doc


def _bounded_neighbor_piece(text: str, max_chars: int, take_tail: bool) -> str:
    text = (text or "").strip()
    if max_chars <= 0 or not text:
        return ""
    if len(text) <= max_chars:
        return text
    return text[-max_chars:] if take_tail else text[:max_chars]


def _section_values(metadata: Optional[Dict[str, Any]]) -> List[str]:
    if not isinstance(metadata, dict):
        return []
    raw = metadata.get("section") or metadata.get("section_path") or []
    if isinstance(raw, str):
        raw = [raw]
    return [str(x).strip() for x in raw if str(x).strip()]


def _neighbor_metadata(chunk: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    if not isinstance(chunk, dict):
        return {}
    value = chunk.get("metadata")
    return value if isinstance(value, dict) else {}


def _section_related(anchor_meta: Dict[str, Any], neighbor: Optional[Dict[str, Any]]) -> bool:
    a = _section_values(anchor_meta)
    b = _section_values(_neighbor_metadata(neighbor))
    if not a or not b:
        return False
    return bool(set(a) & set(b)) or a[-1] == b[-1]


_PREVIOUS_CONTINUATION_RE = re.compile(
    r"^(?:اما|بنابراین|از\s+این\s+رو|در\s+نتیجه|پس|همچنین|از\s+سوی\s+دیگر|"
    r"در\s+پاسخ|پاسخ|قلت|می\s*گوییم|اکنون|حال|دوم|سوم|چهارم|پنجم|"
    r"این\s+احتمال|این\s+دیدگاه|این\s+نظر|وی|ایشان)\b",
    re.IGNORECASE,
)
_NEXT_CONTINUATION_RE = re.compile(
    r"(?:اکنون\s+(?:این\s+)?س[ؤو]ال|حال\s+(?:این\s+)?س[ؤو]ال|"
    r"عبارت(?:ند|\s+است)\s+از|تقسیم\s+می\s*شود|اقسام\s+(?:آن|عبارت)|"
    r"در\s+ادامه|پاسخ\s+(?:این|آن)|اشکال\s+(?:این|آن)|"
    r"اثبات\s+(?:این|آن)|نتیجه\s+(?:این|آن)|به\s+شرح\s+زیر)\s*[:：]?$",
    re.IGNORECASE,
)


def _context_sufficiency_policy(req: RunRequest) -> Dict[str, Any]:
    """Cheap boundary-aware policy before spending neighbor context.

    The semantic target planner remains the final guard.  This stage only decides
    whether a previous/next chunk is plausibly needed to complete a dependency.
    """
    anchor = (req.text or "").strip()
    if not anchor or not req.enable_context_expansion:
        return {"use_previous": False, "use_next": False, "reason": "disabled_or_empty"}

    first = re.sub(r"\s+", " ", anchor[:500]).strip()
    last = re.sub(r"\s+", " ", anchor[-900:]).strip()
    anchor_meta = req.metadata or {}

    prev_score = 0
    next_score = 0
    reasons: List[str] = []

    if req.previous_chunk:
        if _PREVIOUS_CONTINUATION_RE.search(first):
            prev_score += 2
            reasons.append("anchor_starts_as_continuation")
        if re.search(r"(?:اشکال|اعتراض|پاسخ|مقدمه)\s*(?:دوم|سوم|چهارم)", first[:300]):
            prev_score += 2
            reasons.append("numbered_reasoning_dependency")
        if _section_related(anchor_meta, req.previous_chunk):
            prev_score += 1
            reasons.append("previous_same_section")
        if first and first[0] in {"،", ";", "؛", ")", "]"}:
            prev_score += 1

    if req.next_chunk:
        if _NEXT_CONTINUATION_RE.search(last):
            next_score += 2
            reasons.append("anchor_ends_with_open_dependency")
        if re.search(r"(?:اشکال|اعتراض|پاسخ|برهان|استدلال)\s*(?:این|دوم|سوم|بعدی|زیر)\s*[:：]?$", last):
            next_score += 2
            reasons.append("open_reasoning_dependency")
        # A question introduced near the end of a philosophical/expository chunk
        # is a strong signal that its answer may start in the next chunk.
        if re.search(r"(?:اکنون|حال|پس).*س[ؤو]ال.{0,260}[؟?]$", last, re.IGNORECASE):
            next_score += 2
            reasons.append("open_question_at_boundary")
        if _section_related(anchor_meta, req.next_chunk):
            next_score += 1
            reasons.append("next_same_section")
        if last and last[-1] not in {".", "؟", "?", "!", "؛", ";", ":", "：", "\n"}:
            next_score += 1
            reasons.append("non_terminal_anchor_end")

    # When neither side reaches the threshold, keep the anchor isolated.  A
    # same-section signal plus one boundary signal is enough; an explicit open
    # question/continuation cue is enough by itself.
    return {
        "use_previous": bool(req.previous_chunk and prev_score >= 2),
        "use_next": bool(req.next_chunk and next_score >= 2),
        "previous_score": prev_score,
        "next_score": next_score,
        "reason": reasons or ["anchor_appears_self_contained"],
    }


def _assemble_instruction_context(req: RunRequest) -> Dict[str, Any]:
    """Build a bounded source context while keeping the anchor chunk explicit.

    The value assessor can use bounded neighbors to resolve anchor dependencies.
    Structural filtering still runs on the anchor alone. The generator receives both the
    anchor and supporting context and is instructed to plan targets anchored in
    the anchor chunk. This recovers split arguments/enumerations without changing
    the chunker output or allowing a weak chunk to piggyback on a good neighbor.
    """
    anchor = (req.text or "").strip()
    if not req.enable_context_expansion or not anchor:
        return {
            "anchor_text": anchor,
            "generation_context": anchor,
            "used_previous": False,
            "used_next": False,
            "previous_chunk_id": "",
            "next_chunk_id": "",
            "context_chars": len(anchor),
            "anchor_chars": len(anchor),
        }

    anchor_doc = str(req.metadata.get("doc") or req.metadata.get("source_doc") or req.source_file or "").strip()
    policy = _context_sufficiency_policy(req)
    prev = (
        req.previous_chunk
        if policy.get("use_previous") and _same_source_neighbor(anchor_doc, req.previous_chunk)
        else None
    )
    nxt = (
        req.next_chunk
        if policy.get("use_next") and _same_source_neighbor(anchor_doc, req.next_chunk)
        else None
    )

    total_budget = max(int(req.context_max_chars), len(anchor))
    remaining = max(0, total_budget - len(anchor))
    per_neighbor_cap = max(0, int(req.context_neighbor_max_chars))

    # Give available neighbors an equal first allocation. Unused space is then
    # donated to the other side. The tail of the previous chunk and the head of
    # the next chunk are the most useful regions for boundary repair.
    available = [x for x in (prev, nxt) if x]
    first_share = min(per_neighbor_cap, remaining // max(len(available), 1)) if available else 0
    prev_text = _bounded_neighbor_piece(_chunk_text_value(prev), first_share, take_tail=True) if prev else ""
    next_text = _bounded_neighbor_piece(_chunk_text_value(nxt), first_share, take_tail=False) if nxt else ""
    remaining -= len(prev_text) + len(next_text)

    if remaining > 0 and prev:
        full_prev = _chunk_text_value(prev)
        extra_cap = min(per_neighbor_cap, len(full_prev))
        wanted = max(0, extra_cap - len(prev_text))
        if wanted:
            prev_text = _bounded_neighbor_piece(full_prev, len(prev_text) + min(wanted, remaining), take_tail=True)
            remaining = max(0, total_budget - len(anchor) - len(prev_text) - len(next_text))
    if remaining > 0 and nxt:
        full_next = _chunk_text_value(nxt)
        extra_cap = min(per_neighbor_cap, len(full_next))
        wanted = max(0, extra_cap - len(next_text))
        if wanted:
            next_text = _bounded_neighbor_piece(full_next, len(next_text) + min(wanted, remaining), take_tail=False)

    parts: List[str] = []
    if prev_text:
        parts.append("[PREVIOUS_SUPPORTING_CONTEXT]\n" + prev_text)
    parts.append("[ANCHOR_CHUNK]\n" + anchor)
    if next_text:
        parts.append("[NEXT_SUPPORTING_CONTEXT]\n" + next_text)
    generation_context = "\n\n".join(parts).strip()

    return {
        "anchor_text": anchor,
        "generation_context": generation_context,
        "used_previous": bool(prev_text),
        "used_next": bool(next_text),
        "previous_chunk_id": _chunk_id_value(prev),
        "next_chunk_id": _chunk_id_value(nxt),
        "context_chars": len(generation_context),
        "anchor_chars": len(anchor),
        "context_policy": policy,
    }


_INSTRUCTION_STOPWORDS = {
    "است", "هست", "بود", "شد", "می", "شود", "شده", "که", "و", "یا", "از", "به", "در", "را", "با", "برای",
    "این", "آن", "یک", "چه", "چیست", "کدام", "چگونه", "چرا", "طبق", "بر", "اساس", "متن", "منبع", "لطفا", "لطفاً",
    "مورد", "درباره", "بیان", "کنید", "کند", "کن", "آیا", "the", "a", "an", "of", "to", "in", "is", "are",
    "what", "how", "why", "according", "source", "text",
}


def _normalize_instruction_text(text: str) -> str:
    text = (text or "").translate(_PERSIAN_NORMALIZE_TABLE).lower()
    text = re.sub(r"[ـ‌\u200c\u200f\u202a-\u202e]", " ", text)
    text = re.sub(r"[^0-9۰-۹a-z\u0600-\u06ff]+", " ", text)
    return re.sub(r"\s+", " ", text).strip()


def _instruction_tokens(text: str) -> set:
    return {
        tok for tok in _normalize_instruction_text(text).split()
        if len(tok) > 1 and tok not in _INSTRUCTION_STOPWORDS
    }


def _set_jaccard(a: set, b: set) -> float:
    if not a or not b:
        return 0.0
    return len(a & b) / max(len(a | b), 1)


def _char_ngrams(text: str, n: int = 3) -> set:
    compact = _normalize_instruction_text(text).replace(" ", "")
    if len(compact) < n:
        return {compact} if compact else set()
    return {compact[i:i+n] for i in range(len(compact) - n + 1)}


def _pair_question(item: Dict[str, Any]) -> str:
    return str((item.get("persian", {}) or {}).get("question") or (item.get("english", {}) or {}).get("question") or (item.get("source_pair", {}) or {}).get("instruction") or "")


def _pair_answer(item: Dict[str, Any]) -> str:
    return str((item.get("persian", {}) or {}).get("response") or (item.get("english", {}) or {}).get("response") or (item.get("source_pair", {}) or {}).get("response") or "")


def _pair_generation_metadata(item: Dict[str, Any]) -> Dict[str, Any]:
    source_pair = item.get("source_pair", {}) or {}
    return source_pair.get("metadata", {}) or {}


def _pair_planned_register(item: Dict[str, Any], key: str) -> str:
    plan = _pair_generation_metadata(item).get("unified_task_plan") or {}
    style = plan.get("style") if isinstance(plan, dict) else {}
    return str((style or {}).get(key) or "not_recorded") if isinstance(style, dict) else "not_recorded"


def _pair_target_id(item: Dict[str, Any]) -> str:
    target = _pair_generation_metadata(item).get("semantic_target", {}) or {}
    return str(target.get("target_id") or target.get("id") or "").strip()


def _pair_target_text(item: Dict[str, Any]) -> str:
    target = _pair_generation_metadata(item).get("semantic_target", {}) or {}
    evidence = target.get("evidence", []) or []
    if not isinstance(evidence, list):
        evidence = [str(evidence)]
    return " ".join([str(target.get("summary") or "")] + [str(x) for x in evidence])


def _instruction_semantic_similarity(
    a: Dict[str, Any], b: Dict[str, Any], *,
    tokens=_instruction_tokens, ngrams=_char_ngrams, normalize=_normalize_instruction_text,
) -> float:
    qa, qb = _pair_question(a), _pair_question(b)
    aa, ab = _pair_answer(a), _pair_answer(b)
    q_token = _set_jaccard(tokens(qa), tokens(qb))
    q_char = _set_jaccard(ngrams(qa), ngrams(qb))
    # SequenceMatcher helps when Persian paraphrases differ mainly in function
    # words or word order; token/char overlap keeps it from over-triggering.
    q_seq = SequenceMatcher(None, normalize(qa), normalize(qb)).ratio()
    q_sim = max(q_token, 0.45 * q_token + 0.35 * q_char + 0.20 * q_seq)
    a_sim = _set_jaccard(tokens(aa), tokens(ab))
    base = 0.76 * q_sim + 0.24 * a_sim

    # Generator-side target planning gives the selector a stronger semantic key
    # than surface wording. The same target should normally consume only one
    # dataset slot even when phrased as QA/extraction/explanation.
    target_a, target_b = _pair_target_id(a), _pair_target_id(b)
    # A target_id is LOCAL to its chunk (e.g. "target_1" occurs in every
    # chunk).  Never treat matching local IDs from distinct/unknown chunks as
    # evidence of the same learning target.
    chunk_a, chunk_b = _pair_source_chunk_id(a), _pair_source_chunk_id(b)
    if target_a and target_a == target_b and chunk_a and chunk_a == chunk_b:
        base = max(base, 0.94)
    else:
        target_sim = _set_jaccard(
            tokens(_pair_target_text(a)),
            tokens(_pair_target_text(b)),
        )
        # A generic target summary ("امکان", "کار تیمی") is NOT proof
        # that two different cognitive operations are duplicates.  Only
        # strengthen same-skill comparisons with substantive target context
        # and at least moderate question overlap.  The ordinary Q/A score
        # still catches near-identical outputs across task labels.
        skill_a = _instruction_diversity_signature(a)["task"]
        skill_b = _instruction_diversity_signature(b)["task"]
        target_terms = min(
            len(tokens(_pair_target_text(a))),
            len(tokens(_pair_target_text(b))),
        )
        if skill_a == skill_b and target_terms >= 3 and q_sim >= 0.35 and target_sim >= 0.72:
            base = max(base, 0.86 * target_sim + 0.10)

    return round(min(base, 1.0), 4)


def _select_instruction_dataset_pairs(
    evaluated_pairs: List[Dict[str, Any]],
    max_pairs: Optional[int],
) -> List[str]:
    """Quality-first MMR selection with semantic duplicate suppression.

    Task labels and presentation formats are only small tie-breakers.  Semantic
    novelty is measured from the actual question/answer target, so QA vs
    extraction paraphrases of the same fact no longer count as diversity.
    """
    accepted = [p for p in evaluated_pairs if p.get("final_decision") == "accept"]
    if not accepted:
        return []

    budget = len(accepted) if max_pairs is None else max(0, int(max_pairs))
    if budget <= 0:
        return []

    # Deterministic ordering makes equal-score runs reproducible.
    remaining = sorted(
        accepted,
        key=lambda p: (-float(p.get("final_score", 0.0) or 0.0), int(p.get("original_idx", 0))),
    )
    selected: List[Dict[str, Any]] = []
    seen_tasks, seen_formats = set(), set()
    seen_difficulty_bands = set()

    HARD_DUPLICATE = 0.84
    NEAR_DUPLICATE = 0.68

    while remaining and len(selected) < budget:
        best = None
        best_score = -1e9
        best_max_similarity = 0.0

        for item in remaining:
            quality = float(item.get("final_score", 0.0) or 0.0)
            sig = _instruction_diversity_signature(item)
            max_similarity = max(
                (_instruction_semantic_similarity(item, prior) for prior in selected),
                default=0.0,
            )

            # Hard semantic duplicate: do not spend dataset budget on it even if
            # a different task/format label was used.
            if max_similarity >= HARD_DUPLICATE:
                item["selected_for_dataset"] = False
                item["semantic_similarity_to_selected"] = round(max_similarity, 4)
                item["selection_reason"] = "semantic_duplicate"
                continue

            semantic_novelty = 1.0 - max_similarity
            task_bonus = 0.07 if sig["task"] not in seen_tasks else 0.0
            format_bonus = 0.025 if sig["format"] not in seen_formats else 0.0
            near_dup_penalty = 0.20 if max_similarity >= NEAR_DUPLICATE else 0.0

            # Scores are on a 0-5 scale. Semantic novelty is strong enough to
            # break saturated 5.0 ties, but not strong enough to rescue a lower
            # quality sample over a materially better one.
            rating = final_label(item) if difficulty_enabled() else None
            difficulty_bonus = 0.015 if rating and rating["band"] not in seen_difficulty_bands else 0.0
            score = quality + 0.34 * semantic_novelty + task_bonus + format_bonus + difficulty_bonus - near_dup_penalty

            if score > best_score:
                best = item
                best_score = score
                best_max_similarity = max_similarity

        if best is None:
            break

        remaining.remove(best)
        best["selection_score"] = round(best_score, 4)
        best["semantic_similarity_to_selected"] = round(best_max_similarity, 4)
        best["selected_for_dataset"] = True
        best["selection_reason"] = "quality_semantic_mmr"
        selected.append(best)
        rating = final_label(best) if difficulty_enabled() else None
        if rating:
            seen_difficulty_bands.add(rating["band"])
        sig = _instruction_diversity_signature(best)
        seen_tasks.add(sig["task"])
        seen_formats.add(sig["format"])

        # Remove items that became hard duplicates of the newly selected pair.
        still_remaining: List[Dict[str, Any]] = []
        for item in remaining:
            sim = _instruction_semantic_similarity(item, best)
            if sim >= HARD_DUPLICATE:
                item["selected_for_dataset"] = False
                item["semantic_similarity_to_selected"] = round(sim, 4)
                item["selection_reason"] = "semantic_duplicate"
            else:
                still_remaining.append(item)
        remaining = still_remaining

    # Good-but-unselected candidates remain visible in review_all_evaluated.
    for item in accepted:
        if not item.get("selected_for_dataset") and not item.get("selection_reason"):
            item["selection_reason"] = "pair_budget_after_semantic_rerank"

    return [str(p.get("id", "")) for p in selected]


def _pair_target_summary(item: Dict[str, Any]) -> str:
    target = _pair_generation_metadata(item).get("semantic_target", {}) or {}
    return str(target.get("summary") or "").strip()


def _pair_source_chunk_id(item: Dict[str, Any]) -> str:
    source_pair = item.get("source_pair", {}) or {}
    return str(
        source_pair.get("source_chunk_id")
        or (item.get("book_selection", {}) or {}).get("source_sample_id")
        or (_pair_generation_metadata(item).get("source_sample_id"))
        or ""
    ).strip()


def _pair_concept_similarity(
    a: Dict[str, Any], b: Dict[str, Any], *,
    tokens=_instruction_tokens, ngrams=_char_ngrams, normalize=_normalize_instruction_text,
) -> float:
    """Broader-than-duplicate similarity used only for concept-family budgets."""
    sa = _pair_target_summary(a) or _pair_question(a)
    sb = _pair_target_summary(b) or _pair_question(b)
    token = _set_jaccard(tokens(sa), tokens(sb))
    char = _set_jaccard(ngrams(sa), ngrams(sb))
    seq = SequenceMatcher(None, normalize(sa), normalize(sb)).ratio()
    return round(max(token, 0.55 * token + 0.25 * char + 0.20 * seq), 4)


def _pair_quality_rank_score(item: Dict[str, Any]) -> float:
    """Selection-only quality score; quality gating remains evaluator-owned."""
    explicit = item.get("selection_quality_score")
    if explicit is not None:
        try:
            return float(explicit)
        except Exception:
            pass

    scores = item.get("llm_scores", {}) or {}
    def s(name: str, fallback: float) -> float:
        try:
            value = scores.get(name)
            return fallback if value is None else float(value)
        except Exception:
            return fallback

    final = float(item.get("final_score", 0.0) or 0.0)
    grounded = s("groundedness", final)
    complete = s("completeness", final)
    useful = s("usefulness_as_sft_sample", final)
    clear = s("instruction_clarity", final)
    self_contained = s("self_containedness", final)
    critical_min = min(grounded, complete, clear, self_contained)
    # The minimum critical dimension prevents a saturated average from hiding a
    # weak link; usefulness breaks many 4.9/5.0 ties without changing pass/fail.
    return round(
        0.30 * final
        + 0.25 * critical_min
        + 0.15 * grounded
        + 0.12 * complete
        + 0.10 * useful
        + 0.08 * clear,
        4,
    )


def _select_instruction_book_pairs(
    evaluated_pairs: List[Dict[str, Any]],
    max_pairs: int,
    max_per_concept: int,
) -> List[Dict[str, Any]]:
    """Global quality-first MMR across all chunks in one book.

    This is deliberately separate from the local chunk selector.  It removes
    duplicates that arise from overlapping chunks and caps dense concept
    families so one topic cannot consume the whole book budget.
    """
    accepted = [p for p in evaluated_pairs if p.get("quality_decision", p.get("final_decision")) == "accept"]
    if not accepted:
        return []

    budget = max(1, min(int(max_pairs), len(accepted)))
    max_per_concept = max(1, int(max_per_concept))
    remaining = sorted(
        accepted,
        key=lambda p: (-_pair_quality_rank_score(p), str(p.get("id", ""))),
    )
    selected: List[Dict[str, Any]] = []
    seen_tasks: set = set()
    seen_chunks: set = set()
    seen_question_registers: set = set()
    seen_answer_registers: set = set()
    seen_difficulty_bands: set = set()

    tasks = {id(item): _instruction_diversity_signature(item)["task"] for item in remaining}
    # Each candidate sees one new selected pair per round. Keep its maxima and
    # same-skill concept count instead of rescanning all previously selected pairs.
    similarities = dict.fromkeys(tasks, (0.0, 0.0, 0))
    tokens = lru_cache(maxsize=None)(_instruction_tokens)
    ngrams = lru_cache(maxsize=None)(_char_ngrams)
    normalize = lru_cache(maxsize=None)(_normalize_instruction_text)

    HARD_DUPLICATE = 0.84
    NEAR_DUPLICATE = 0.68
    CONCEPT_FAMILY = 0.60

    while remaining and len(selected) < budget:
        best: Optional[Dict[str, Any]] = None
        best_score = -1e9
        best_sim = 0.0
        best_concept_count = 0

        for item in remaining:
            max_dup, max_concept_sim, concept_count = similarities[id(item)]
            if concept_count >= max_per_concept:
                item["selection_reason"] = "book_concept_budget"
                item["selected_for_dataset"] = False
                item["book_concept_family_count"] = concept_count
                continue

            quality = _pair_quality_rank_score(item)
            novelty = 1.0 - max_dup
            concept_novelty = 1.0 - max_concept_sim
            task = tasks[id(item)]
            source_chunk = _pair_source_chunk_id(item)
            task_bonus = 0.06 if task and task not in seen_tasks else 0.0
            chunk_bonus = 0.035 if source_chunk and source_chunk not in seen_chunks else 0.0
            # Small TIE-BREAKER only: encourage naturally diverse question and
            # answer registers among equally good, independently supported
            # examples. This never changes evidence/quality gates or imposes
            # a hard style quota.
            q_register = _pair_planned_register(item, "question_register")
            a_register = _pair_planned_register(item, "answer_register")
            register_bonus = (
                (0.012 if q_register != "not_recorded" and q_register not in seen_question_registers else 0.0)
                + (0.012 if a_register != "not_recorded" and a_register not in seen_answer_registers else 0.0)
            )
            rating = final_label(item) if difficulty_enabled() else None
            difficulty_bonus = 0.015 if rating and rating["band"] not in seen_difficulty_bands else 0.0
            near_penalty = 0.22 if max_dup >= NEAR_DUPLICATE else 0.0
            concept_pressure = 0.08 * concept_count

            score = (
                quality
                + 0.38 * novelty
                + 0.12 * concept_novelty
                + task_bonus
                + chunk_bonus
                + register_bonus
                + difficulty_bonus
                - near_penalty
                - concept_pressure
            )
            if score > best_score:
                best = item
                best_score = score
                best_sim = max_dup
                best_concept_count = concept_count

        if best is None:
            break

        remaining.remove(best)
        best["selected_for_dataset"] = True
        best["final_decision"] = "accept"
        best["selection_reason"] = "book_quality_semantic_mmr"
        best["book_selection_score"] = round(best_score, 4)
        best["book_semantic_similarity"] = round(best_sim, 4)
        best["book_concept_family_count_before"] = best_concept_count
        selected.append(best)
        rating = final_label(best) if difficulty_enabled() else None
        if rating:
            seen_difficulty_bands.add(rating["band"])

        best_task = tasks[id(best)]
        if best_task:
            seen_tasks.add(best_task)
        source_chunk = _pair_source_chunk_id(best)
        if source_chunk:
            seen_chunks.add(source_chunk)
        if _pair_planned_register(best, "question_register") != "not_recorded":
            seen_question_registers.add(_pair_planned_register(best, "question_register"))
        if _pair_planned_register(best, "answer_register") != "not_recorded":
            seen_answer_registers.add(_pair_planned_register(best, "answer_register"))

        still: List[Dict[str, Any]] = []
        for item in remaining:
            sim = _instruction_semantic_similarity(item, best, tokens=tokens, ngrams=ngrams, normalize=normalize)
            if sim >= HARD_DUPLICATE:
                item["selected_for_dataset"] = False
                item["selection_reason"] = "book_semantic_duplicate"
                item["book_semantic_similarity"] = round(sim, 4)
            else:
                still.append(item)
                if len(selected) < budget:
                    key = id(item)
                    max_dup, max_concept_sim, concept_count = similarities[key]
                    concept_sim = _pair_concept_similarity(item, best, tokens=tokens, ngrams=ngrams, normalize=normalize)
                    # Distinct skills may cover the same concept independently.
                    if tasks[key] == best_task and concept_sim >= CONCEPT_FAMILY:
                        concept_count += 1
                    similarities[key] = max(max_dup, sim), max(max_concept_sim, concept_sim), concept_count
        remaining = still

    selected_ids = {str(x.get("id", "")) for x in selected}
    for item in accepted:
        if str(item.get("id", "")) not in selected_ids:
            item["selected_for_dataset"] = False
            item["final_decision"] = "reject"
            item.setdefault("selection_reason", "book_pair_budget")

    return selected


async def _run_instruction_candidates_rolling(client, candidate_pairs, req):
    """Bounded rolling evaluation, with results in original order."""
    limit = max(1, int(req.pair_concurrency))
    timeout_sec = float(os.getenv("SFT_PAIR_TIMEOUT_SEC", "600"))
    results = [None] * len(candidate_pairs)
    pending = {}
    source = iter(enumerate(candidate_pairs))

    async def evaluate(index, pair):
        try:
            return await asyncio.wait_for(
                _process_one_pair(client, pair, index, req),
                timeout=timeout_sec,
            )
        except asyncio.TimeoutError:
            logger.warning(
                "SFT pair timeout index=%s timeout_sec=%s",
                index, timeout_sec,
            )
            return {
                "id": f"timeout_{index}",
                "original_idx": index,
                "error": "pair_timeout",
                "final_decision": "reject",
            }

    def refill():
        while len(pending) < limit:
            try:
                index, pair = next(source)
            except StopIteration:
                break

            task = asyncio.create_task(evaluate(index, pair))
            pending[task] = index

    refill()

    try:
        while pending:
            done, _ = await asyncio.wait(
                pending,
                return_when=asyncio.FIRST_COMPLETED,
            )

            for task in done:
                index = pending.pop(task)

                try:
                    results[index] = task.result()
                except Exception as exc:
                    logger.error(
                        "SFT pair failed index=%s type=%s error=%r",
                        index,
                        type(exc).__name__,
                        exc,
                    )
                    results[index] = {
                        "id": f"error_{index}",
                        "original_idx": index,
                        "error": str(exc),
                        "final_decision": "reject",
                    }

            refill()

    finally:
        for task in pending:
            task.cancel()

        if pending:
            await asyncio.gather(
                *pending,
                return_exceptions=True,
            )

    return [item for item in results if item is not None]


async def run_instruction_branch(
    client: httpx.AsyncClient,
    req: RunRequest,
) -> Dict[str, Any]:
    total_start = time.perf_counter()
    timings: Dict[str, Any] = {}

    chunk_payload = {
        "chunk_id": req.chunk_id,
        "source_file": req.source_file,
        "content": req.text,
        "chunk_index": 0,
        "total_chunks": 1,
        "metadata": req.metadata,
    }

    # Assemble context before assessment; never replace the anchor content.
    step_start = time.perf_counter()
    context_assembly = _assemble_instruction_context(req)
    timings["context_assembly_sec"] = elapsed_sec(step_start)
    if (context_assembly["used_previous"] or context_assembly["used_next"]) and os.getenv("SFT_CONTEXT_AWARE_ASSESSMENT", "1") != "0":
        chunk_payload["supporting_context"] = context_assembly["generation_context"]

    # 1. Assess
    step_start = time.perf_counter()
    assessment_result = await post_json(
        client,
        f"{INSTRUCTION_ASSESSMENT_URL}/assess",
        chunk_payload,
    )
    timings["instruction_value_assessment_sec"] = elapsed_sec(step_start)

    assessment = assessment_result["assessment"]
    if assessment.get("decision") == "reject":
        timings["total_sec"] = elapsed_sec(total_start)
        return {
            "mode": "instruction",
            "final_decision": "reject",
            "instruction_value_assessment": assessment_result,
            "chunk_outcome": "heuristic_reject" if not assessment.get("layer1_passed") else "assessment_reject",
            "timings": timings,
            "telemetry": {
                "instruction_value_assessment": assessment_result.get("telemetry", {}),
                "overall": {
                    "status": "completed",
                    "stopped_at": "instruction_value_assessment",
                    "elapsed_sec": timings.get("total_sec", 0.0),
                },
            },
        }

    # 2. Generate source-language pairs using the anchor plus bounded supporting
    # neighbor context. The generator is responsible for keeping semantic targets
    # anchored in the original chunk.
    step_start = time.perf_counter()
    generation_result = await post_json(
        client,
        f"{GENERATE_INSTRUCTION_URL}/generate",
        {
            "chunk": assessment_result["chunk"],
            "assessment": assessment,
            "num_variations_per_task": req.num_variations_per_task,
            # Generation happens in the source language. English sources then
            # follow the existing translation path; Persian sources remain
            # Persian and skip unnecessary translation.
            "source_language": req.source_language,
            "target_language": req.target_language,
            "metadata": req.metadata,
            "anchor_text": context_assembly["anchor_text"],
            "generation_context": context_assembly["generation_context"],
            "context_metadata": context_assembly,
            "standalone_sft": req.standalone_sft,
            "telemetry_run_id": req.metadata.get("telemetry_run_id") if isinstance(req.metadata, dict) else None,
        },
    )
    timings["generate_instruction_sec"] = elapsed_sec(step_start)
    timings["instruction_value_assessment_service"] = assessment_result.get("telemetry", {}).get("timings", {})
    timings["generate_instruction_service"] = generation_result.get("telemetry", {}).get("timings", {})

    all_pairs = generation_result.get("pairs", [])
    generator_metrics = generation_result.get("telemetry", {}).get("metrics", {})
    planner_reason = generator_metrics.get("unified_planner_reason")
    recovery_reason = generator_metrics.get("unified_planner_recovery_reason")
    # An exhausted backend error or malformed planner response is not a content
    # rejection. Preserve the diagnostics in the raw result for failed chunks.
    planner_failure = next((r for r in (planner_reason, recovery_reason)
                            if r in {"model_error", "invalid_planner_json", "no_model"}), None)
    if not all_pairs and (planner_failure or generator_metrics.get("target_generation_errors")):
        timings["total_sec"] = elapsed_sec(total_start)
        return {
            "mode": "instruction", "final_decision": "reject", "error": True,
            "chunk_outcome": "planner_" + planner_failure if planner_failure else "target_generation_error",
            "instruction_value_assessment": assessment_result, "generation": generation_result,
            "timings": timings, "telemetry": {
                "instruction_value_assessment": assessment_result.get("telemetry", {}),
                "instruction_generation": generation_result.get("telemetry", {}),
            },
        }

    # IMPORTANT: max_pairs is a FINAL DATASET budget, not an instruction to keep
    # the first N generations. Evaluate the candidate pool first; select the best
    # diverse accepted samples only after quality scoring.
    candidate_pairs = all_pairs

    # 3. Translate and evaluate with a rolling work window.
    concurrency = req.pair_concurrency
    candidate_processing_start = time.perf_counter()
    final_pairs = await _run_instruction_candidates_rolling(
        client, candidate_pairs, req
    )

    timings["candidate_processing_wall_sec"] = elapsed_sec(candidate_processing_start)
    timings["pair_translate_sum_sec"] = round(sum(float(p.get("timings", {}).get("translate_pair_sec", 0.0) or 0.0) for p in final_pairs), 3)
    timings["pair_evaluate_sum_sec"] = round(sum(float(p.get("timings", {}).get("evaluate_pair_sec", 0.0) or 0.0) for p in final_pairs), 3)
    timings["pair_total_sum_sec"] = round(sum(float(p.get("timings", {}).get("pair_total_sec", 0.0) or 0.0) for p in final_pairs), 3)
    timings["translation_service_llm_sum_sec"] = round(sum(float(p.get("service_telemetry", {}).get("translation", {}).get("timings", {}).get("llm_call_sum_sec", 0.0) or 0.0) for p in final_pairs), 3)
    timings["evaluation_service_llm_sum_sec"] = round(sum(float(p.get("service_telemetry", {}).get("evaluation", {}).get("timings", {}).get("llm_call_sum_sec", 0.0) or 0.0) for p in final_pairs), 3)

    final_pairs.sort(key=lambda x: x.get("original_idx", 0))

    selection_start = time.perf_counter()
    selected_ids = set(_select_instruction_dataset_pairs(final_pairs, req.max_pairs))
    quality_pass_count = sum(1 for p in final_pairs if p.get("final_decision") == "accept")

    # Enforce max_pairs after evaluation. Preserve the evaluator decision so it is
    # still possible to analyze good-but-unselected candidates offline.
    for item in final_pairs:
        eval_decision = item.get("final_decision", "reject")
        item["quality_decision"] = eval_decision
        item_id = str(item.get("id", ""))
        if eval_decision == "accept" and item_id in selected_ids:
            item["selected_for_dataset"] = True
            item["final_decision"] = "accept"
        elif eval_decision == "accept":
            item["selected_for_dataset"] = False
            item["final_decision"] = "reject"
            item.setdefault("llm_error_tags", []).append("quality_pass_but_not_selected")
            item.setdefault("selection_reason", "pair_budget_after_semantic_rerank")
        else:
            item["selected_for_dataset"] = False

    keep_count = sum(1 for p in final_pairs if p.get("final_decision") == "accept")
    # Auditable separation of: evaluator quality pass -> chunk selection ->
    # later book-level selection in Book2SFT. No change to selection ranking.
    selection_audit = _summarize_instruction_selection(
        final_pairs, quality_pass_count=quality_pass_count,
        selected_count=keep_count, requested_max_pairs=req.max_pairs,
    )
    timings["final_selection_sec"] = elapsed_sec(selection_start)

    timings["total_sec"] = elapsed_sec(total_start)
    timings["generated_pairs_count"] = len(all_pairs)
    timings["processed_pairs_count"] = len(candidate_pairs)
    timings["quality_pass_count"] = quality_pass_count
    timings["concurrency"] = concurrency

    return {
        "mode": "instruction",
        "final_decision": "accept" if keep_count > 0 else "reject",
        "chunk_outcome": ("accepted" if keep_count else
                          "final_evaluation_or_selection_reject" if all_pairs else
                          "planner_no_targets" if not generator_metrics.get("semantic_targets_planned") else
                          "generation_or_internal_quality_reject"),
        "instruction_value_assessment": assessment_result,
        "context_assembly": context_assembly,
        "generation": generation_result,
        "generated_pairs_count": len(all_pairs),
        "processed_pairs_count": len(candidate_pairs),
        "quality_pass_count": quality_pass_count,
        "keep_count": keep_count,
        "selection_audit": selection_audit,
        "final_pairs": final_pairs,
        "selected_final_pairs": [p for p in final_pairs if p.get("final_decision") == "accept"],
        "timings": timings,
        "telemetry": {
            "instruction_value_assessment": assessment_result.get("telemetry", {}),
            "instruction_generation": generation_result.get("telemetry", {}),
            "candidate_processing": {
                "progress": {
                    "completed": len(final_pairs),
                    "total": len(candidate_pairs),
                    "percent": 100.0 if len(candidate_pairs) == 0 else round((len(final_pairs) / len(candidate_pairs)) * 100.0, 2),
                },
                "timings": {
                    "wall_sec": timings.get("candidate_processing_wall_sec", 0.0),
                    "translate_sum_sec": timings.get("pair_translate_sum_sec", 0.0),
                    "evaluate_sum_sec": timings.get("pair_evaluate_sum_sec", 0.0),
                    "pair_total_sum_sec": timings.get("pair_total_sum_sec", 0.0),
                    "translation_llm_sum_sec": timings.get("translation_service_llm_sum_sec", 0.0),
                    "evaluation_llm_sum_sec": timings.get("evaluation_service_llm_sum_sec", 0.0),
                },
                "concurrency": concurrency,
            },
            "overall": {
                "status": "completed",
                "elapsed_sec": timings.get("total_sec", 0.0),
                "generated_pairs": len(all_pairs),
                "processed_pairs": len(candidate_pairs),
                "selected_pairs": keep_count,
                "selection_scope": "chunk",
                "quality_pass_not_selected": selection_audit['quality_pass_not_selected_count'],
            },
        },
    }


def _summarize_instruction_selection(
    final_pairs: List[Dict[str, Any]], *, quality_pass_count: int,
    selected_count: int, requested_max_pairs: Optional[int],
) -> Dict[str, Any]:
    """Report selection provenance without changing rank, threshold or outcome."""
    selection_reasons: Dict[str, int] = {}
    selection_by_task: Dict[str, Dict[str, int]] = {}
    for item in final_pairs:
        reason = str(item.get('selection_reason') or
                     ('selected' if item.get('selected_for_dataset') else 'quality_rejected'))
        selection_reasons[reason] = selection_reasons.get(reason, 0) + 1
        task = str(item.get('task_category') or
                   (item.get('source_pair') or {}).get('task_type') or 'unknown')
        counts = selection_by_task.setdefault(
            task, {'evaluated': 0, 'quality_passed': 0, 'selected': 0})
        counts['evaluated'] += 1
        counts['quality_passed'] += int(item.get('quality_decision') == 'accept')
        counts['selected'] += int(bool(item.get('selected_for_dataset')))
    return {
        'selection_scope': 'chunk',
        'book_selection_applied_here': False,
        'evaluated_count': len(final_pairs),
        'quality_pass_count': quality_pass_count,
        'selected_count': selected_count,
        'quality_pass_not_selected_count': max(0, quality_pass_count - selected_count),
        'requested_max_pairs': requested_max_pairs,
        'reason_counts': selection_reasons,
        'by_task': selection_by_task,
    }


def _difficulty_output(eval_res: Dict[str, Any], pair: Dict[str, Any]) -> Dict[str, Any]:
    if not difficulty_enabled():
        return {}
    rating = final_label({"difficulty": eval_res.get("difficulty")})
    planned = (pair.get("metadata") or {}).get("difficulty_plan") or {}
    planned_score = planned.get("score") if isinstance(planned, dict) else None
    if rating and type(planned_score) is int and 1 <= planned_score <= 10:
        rating["planned_score"] = planned_score
        rating["score_delta"] = rating["score"] - planned_score
    return {"difficulty": rating}


async def _process_one_pair(
    client: httpx.AsyncClient,
    pair: Dict[str, Any],
    idx: int,
    req: RunRequest,
) -> Dict[str, Any]:
    pair_start = time.perf_counter()
    pair_timings: Dict[str, Any] = {}

    # Genuine summarization requires its source passage as model input.
    # Keep the short question intact for audit/UI and carry the passage in the
    # OpenOrca system_prompt (Alpaca export uses `input`). All other task
    # types, including philosophical analysis, remain standalone as before.
    passage_task = pair.get("task_type") in {"summarization", "faithful_rewriting"}
    summary_passage = str(pair.get("source_text") or "") if passage_task else ""
    openorca_item = {
        "id": pair.get("pair_id", f"pair_{idx}"),
        "system_prompt": (("متن ورودی برای بازنویسی:\n" if pair.get("task_type") == "faithful_rewriting" else "متن مرجع برای خلاصه‌سازی:\n") + summary_passage) if summary_passage else "",
        "question": pair.get("instruction", ""),
        "response": pair.get("response", ""),
    }

    # Persian source/target skips TRANSLATION only. Quality evaluation is always
    # required and is grounded against the original source chunk.
    sample_text_for_skip = req.text or pair.get("source_text", "") or f"{openorca_item['question']}\n{openorca_item['response']}"
    if should_skip_translation(req.source_language, req.target_language, sample_text_for_skip):
        pair_timings["translate_pair_sec"] = 0.0

        e_start = time.perf_counter()
        eval_res = await post_json(
            client,
            f"{TRANSLATION_EVALUATION_URL}/evaluate",
            {
                "mode": "instruction",
                "id": openorca_item["id"],
                "source_context": pair.get("source_text", "") or req.text,
                "english": {
                    "system_prompt": openorca_item["system_prompt"],
                    "question": openorca_item["question"],
                    "response": openorca_item["response"],
                },
                "persian": {
                    "system_prompt": openorca_item["system_prompt"],
                    "question": openorca_item["question"],
                    "response": openorca_item["response"],
                },
                "subject_category": "General Knowledge",
                "task_category": pair.get("task_type", "Question Answering"),
                "metadata": {
                    "translation_skipped": True,
                    "generation_metadata": pair.get("metadata", {}),
                    "standalone_sft": bool(req.standalone_sft and pair.get("task_type") not in {"summarization", "faithful_rewriting"}),
                    "context_assembly": pair.get("metadata", {}).get("context_assembly", {}),
                },
            },
        )
        pair_timings["evaluate_pair_sec"] = elapsed_sec(e_start)
        pair_timings["pair_total_sec"] = elapsed_sec(pair_start)
        return {
            "id": openorca_item["id"],
            "original_idx": idx,
            "subject_category": "General Knowledge",
            "task_category": pair.get("task_type", "Question Answering"),
            "mode": "instruction",
            "translation_skipped": True,
            "english": {
                "system_prompt": openorca_item["system_prompt"],
                "question": openorca_item["question"],
                "response": openorca_item["response"],
            },
            "persian": {
                "system_prompt": openorca_item["system_prompt"],
                "question": openorca_item["question"],
                "response": openorca_item["response"],
            },
            "llm_scores": eval_res.get("llm_scores", {}),
            "llm_summary": eval_res.get("llm_summary", ""),
            "llm_error_tags": eval_res.get("llm_error_tags", []),
            "llm_weighted_score": eval_res.get("llm_weighted_score", 0.0),
            "final_score": eval_res.get("final_score", 0.0),
            "selection_quality_score": eval_res.get("selection_quality_score", eval_res.get("final_score", 0.0)),
            "evidence_audit": eval_res.get("evidence_audit", {}),
            "final_decision": eval_res.get("final_decision", "reject"),
            "source_pair": pair,
            **_difficulty_output(eval_res, pair),
            "service_telemetry": {
                "translation": {
                    "skipped": True,
                    "reason": "source_and_target_are_persian",
                    "timings": {"total_sec": 0.0},
                },
                "evaluation": eval_res.get("telemetry", {}),
            },
            "timings": pair_timings,
        }

    # Translate
    t_start = time.perf_counter()
    trans_res = await post_json(
        client,
        f"{TRANSLATION_URL}/translate",
        {"item": openorca_item, "metadata": req.metadata},
    )
    pair_timings["translate_pair_sec"] = elapsed_sec(t_start)
    persian_item = trans_res["translated_item"]

    # Evaluate
    e_start = time.perf_counter()
    eval_res = await post_json(
        client,
        f"{TRANSLATION_EVALUATION_URL}/evaluate",
        {
            "mode": "instruction",
            "id": openorca_item["id"],
            "source_context": pair.get("source_text", "") or req.text,
            "english": {
                "system_prompt": openorca_item["system_prompt"],
                "question": openorca_item["question"],
                "response": openorca_item["response"],
            },
            "persian": {
                "system_prompt": persian_item.get("system_prompt", ""),
                "question": persian_item.get("question", ""),
                "response": persian_item.get("response", ""),
            },
            "subject_category": persian_item.get("subject_category", "General Knowledge"),
            "task_category": persian_item.get("task_category", "Question Answering"),
            "metadata": {
                "translation_skipped": False,
                "generation_metadata": pair.get("metadata", {}),
                "standalone_sft": bool(req.standalone_sft and pair.get("task_type") not in {"summarization", "faithful_rewriting"}),
                "context_assembly": pair.get("metadata", {}).get("context_assembly", {}),
            },
        },
    )
    pair_timings["evaluate_pair_sec"] = elapsed_sec(e_start)
    pair_timings["pair_total_sec"] = elapsed_sec(pair_start)

    return {
        "id": openorca_item["id"],
        "original_idx": idx,
        "subject_category": persian_item.get("subject_category", "General Knowledge"),
        "task_category": persian_item.get("task_category", "Question Answering"),
        "mode": "instruction",
        "english": {
            "system_prompt": openorca_item["system_prompt"],
            "question": openorca_item["question"],
            "response": openorca_item["response"],
        },
        "persian": {
            "system_prompt": persian_item.get("system_prompt", ""),
            "question": persian_item.get("question", ""),
            "response": persian_item.get("response", ""),
        },
        "llm_scores": eval_res.get("llm_scores", {}),
        "llm_summary": eval_res.get("llm_summary", ""),
        "llm_error_tags": eval_res.get("llm_error_tags", []),
        "llm_weighted_score": eval_res.get("llm_weighted_score", 0.0),
        "final_score": eval_res.get("final_score", 0.0),
        "selection_quality_score": eval_res.get("selection_quality_score", eval_res.get("final_score", 0.0)),
        "evidence_audit": eval_res.get("evidence_audit", {}),
        "final_decision": eval_res.get("final_decision", "reject"),
        "source_pair": pair,
        **_difficulty_output(eval_res, pair),
        "service_telemetry": {
            "translation": trans_res.get("telemetry", {}),
            "evaluation": eval_res.get("telemetry", {}),
        },
        "timings": pair_timings,
    }


# ------------------------------------------------------------------
# DPO Helpers (from your version)
# ------------------------------------------------------------------
def build_single_source(req: RunRequest) -> DPOSourceItem:
    """English comment: Build one DPO source item from top-level fields."""
    source_type = req.dpo_source_type
    if source_type == "auto":
        if req.instruction and req.response:
            source_type = "instruction"
        elif req.text:
            source_type = "raw_text"
        else:
            raise HTTPException(status_code=400, detail="DPO requires text or instruction+response.")
    return DPOSourceItem(
        sample_id=req.chunk_id,
        source_type=source_type,
        text=req.text,
        instruction=req.instruction,
        response=req.response,
        input=req.input,
        metadata={**req.metadata, "source_file": req.source_file},
    )


def source_to_payload(source: DPOSourceItem, req: RunRequest, control: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """English comment: Convert source item to service payload."""
    metadata = {**req.metadata, **source.metadata}
    if req.dpo_teacher_response:
        metadata["teacher_response"] = req.dpo_teacher_response
    if req.dpo_student_response:
        metadata["student_response"] = req.dpo_student_response
    if control:
        metadata["dpo_control"] = control
    return {
        "sample_id": source.sample_id,
        "source_type": source.source_type,
        "text": source.text,
        "instruction": source.instruction,
        "response": source.response,
        "input": source.input,
        "source_language": req.source_language,
        "target_language": req.target_language,
        "domain": req.domain,
        "metadata": metadata,
    }


def build_effective_mixes(req: RunRequest) -> Dict[str, Dict[str, float]]:
    """English comment: Build final normalized distributions from profile + UI restrictions + custom weights."""
    profile = get_profile(req.dpo_profile)
    mixes = {
        "task_type": restrict_or_override_mix(profile.task_type_mix, req.selected_task_types, req.task_type_weights, req.strict_selected_tags),
        "skill": restrict_or_override_mix(profile.skill_mix, req.selected_skills, req.skill_weights, req.strict_selected_tags),
        "defect": restrict_or_override_mix(profile.defect_mix, req.selected_defects, req.defect_weights, req.strict_selected_tags),
        "generation_mode": restrict_or_override_mix(profile.generation_mode_mix, req.selected_generation_modes, req.generation_mode_weights, req.strict_selected_tags),
        "difficulty": restrict_or_override_mix(profile.difficulty_mix, req.selected_difficulties, req.difficulty_weights, req.strict_selected_tags),
        "style": restrict_or_override_mix(profile.style_mix, req.selected_styles, req.style_weights, req.strict_selected_tags),
        "audience": restrict_or_override_mix(profile.audience_mix, req.selected_audiences, req.audience_weights, req.strict_selected_tags),
        "format": restrict_or_override_mix(profile.format_mix, req.selected_formats, req.format_weights, req.strict_selected_tags),
        "scenario": restrict_or_override_mix(getattr(profile, "scenario_mix", {}), req.selected_scenarios, req.scenario_weights, req.strict_selected_tags),
    }
    return {name: normalize_mix(mix) for name, mix in mixes.items()}


def filter_mix_by_allowed(mix: Dict[str, float], allowed: List[str]) -> Dict[str, float]:
    """English comment: Intersect a mix with assessor-allowed values; fallback to original if intersection is empty."""
    if not allowed:
        return mix
    filtered = {k: v for k, v in mix.items() if k in allowed}
    return filtered or mix


def quota_aware_choice(
    mix: Dict[str, float],
    rng: random.Random,
    counters: Optional[Dict[str, int]] = None,
    accepted_count: int = 0,
    enabled: bool = True,
) -> str:
    """English comment: Weighted choice that prefers buckets below their target share."""
    if not enabled or not counters or accepted_count <= 0:
        return weighted_choice(mix, rng)
    adjusted: Dict[str, float] = {}
    next_total = max(accepted_count + 1, 1)
    for key, weight in mix.items():
        target_count = float(weight) * next_total
        current_count = float(counters.get(key, 0))
        deficit = max(target_count - current_count, 0.05)
        adjusted[key] = float(weight) * (1.0 + deficit)
    return weighted_choice(adjusted or mix, rng)


def scenario_defaults(scenario_type: str) -> Dict[str, str]:
    """English comment: Resolve role/conversation defaults for a scenario."""
    mapping = {
        "teacher_student_explanation": {"role_frame": "student_asks_teacher", "conversation_shape": "single_turn", "turn_count": "single"},
        "technical_support_or_debugging": {"role_frame": "developer_assistant", "conversation_shape": "short_context_plus_question", "turn_count": "two_to_three"},
        "short_multi_turn_chat": {"role_frame": "user_assistant", "conversation_shape": "short_multi_turn", "turn_count": "two_to_three"},
        "expert_consultation": {"role_frame": "user_expert", "conversation_shape": "single_turn", "turn_count": "single"},
        "grounded_qa_from_source": {"role_frame": "user_assistant", "conversation_shape": "source_grounded_single_turn", "turn_count": "single"},
        "comparison_decision_help": {"role_frame": "user_advisor", "conversation_shape": "single_turn", "turn_count": "single"},
        "critique_and_improve": {"role_frame": "user_reviewer", "conversation_shape": "single_turn", "turn_count": "single"},
        "summarization_and_rewrite": {"role_frame": "user_editor", "conversation_shape": "single_turn", "turn_count": "single"},
        "fact_checking_or_correction": {"role_frame": "user_fact_checker", "conversation_shape": "single_turn", "turn_count": "single"},
    }
    return mapping.get(scenario_type, {"role_frame": "user_assistant", "conversation_shape": "single_turn", "turn_count": "single"})


def sample_control_spec(
    req: RunRequest,
    mixes: Dict[str, Dict[str, float]],
    assessment: Dict[str, Any],
    rng: random.Random,
    counters: Optional[Dict[str, Dict[str, int]]] = None,
    accepted_count: int = 0,
) -> Dict[str, Any]:
    """English comment: Sample one per-pair control spec from distributions and assessment constraints."""
    counters = counters or {}
    task_mix = filter_mix_by_allowed(mixes["task_type"], assessment.get("allowed_task_types", []))
    skill_mix = filter_mix_by_allowed(mixes["skill"], assessment.get("allowed_skills", []))

    risk_tags = {str(x) for x in assessment.get("risk_tags", [])}
    source_domains = {str(x) for x in assessment.get("source_domains", [])}
    knowledge_or_sensitive = bool(
        risk_tags.intersection({"religious_doctrine", "sensitive_topic", "medical", "legal", "political"})
        or any(x.startswith("religion") or x in {"theology", "law", "medicine"} for x in source_domains)
    )
    if not req.selected_skills and knowledge_or_sensitive and "persian_naturalness" in skill_mix and len(skill_mix) > 1:
        skill_mix = {k: v for k, v in skill_mix.items() if k != "persian_naturalness"} or skill_mix

    task_type = quota_aware_choice(task_mix, rng, counters.get("task_type"), accepted_count, req.enable_quota_aware_sampling)
    skill = quota_aware_choice(skill_mix, rng, counters.get("skill"), accepted_count, req.enable_quota_aware_sampling)
    defect = choose_defect_for_skill(skill, mixes["defect"], rng)
    if req.enable_quota_aware_sampling and counters.get("rejected_defect"):
        compatible = {defect: mixes["defect"].get(defect, 1.0)}
        if compatible:
            defect = quota_aware_choice(compatible, rng, counters.get("rejected_defect"), accepted_count, True)
    generation_mode = quota_aware_choice(mixes["generation_mode"], rng, counters.get("generation_mode"), accepted_count, req.enable_quota_aware_sampling)
    if task_type == "yes_no" and generation_mode == "synthetic_defect" and rng.random() < 0.5:
        generation_mode = "yes_no_preference_pair"
    if skill == "avoid_unjustified_relativism" and rng.random() < 0.7:
        generation_mode = "anti_relativism_pair"
    if skill == "persian_naturalness" and generation_mode not in {"style_preference_pair", "contrastive_pair_generation"}:
        generation_mode = "style_preference_pair"

    style = req.tone_style or quota_aware_choice(mixes["style"], rng, counters.get("style"), accepted_count, req.enable_quota_aware_sampling)
    audience = req.audience or quota_aware_choice(mixes["audience"], rng, counters.get("audience"), accepted_count, req.enable_quota_aware_sampling)
    output_format = req.output_format or quota_aware_choice(mixes["format"], rng, counters.get("format"), accepted_count, req.enable_quota_aware_sampling)
    scenario_mix = mixes.get("scenario") or {"single_turn_user_assistant": 1.0}
    scenario_type = quota_aware_choice(scenario_mix, rng, counters.get("scenario"), accepted_count, req.enable_quota_aware_sampling)
    scenario_meta = scenario_defaults(scenario_type)
    difficulty = quota_aware_choice(mixes["difficulty"], rng, counters.get("difficulty"), accepted_count, req.enable_quota_aware_sampling)
    return {
        "auto_sampled": True,
        "quota_aware": req.enable_quota_aware_sampling,
        "profile": req.dpo_profile,
        "domain": req.domain,
        "scenario_type": scenario_type,
        "role_frame": scenario_meta["role_frame"],
        "conversation_shape": scenario_meta["conversation_shape"],
        "turn_count": scenario_meta["turn_count"],
        "task_type": task_type,
        "skill": skill,
        "preference_axis": skill,
        "rejected_defect": defect,
        "rejected_defect_type": defect,
        "generation_mode": generation_mode,
        "difficulty": difficulty,
        "tone_style": style,
        "style_register": style,
        "audience": audience,
        "target_audience": audience,
        "output_format": output_format,
        "answer_directness": req.answer_directness,
        "confidence_policy": req.confidence_policy,
        "tags": req.dpo_tags,
        "persian_labels": {
            "scenario_type": PERSIAN_LABELS.get(scenario_type, scenario_type),
            "task_type": PERSIAN_LABELS.get(task_type, task_type),
            "skill": PERSIAN_LABELS.get(skill, skill),
            "rejected_defect": PERSIAN_LABELS.get(defect, defect),
        },
    }


def build_dpo_source_plan(source: DPOSourceItem, assessment: Dict[str, Any], req: RunRequest) -> Dict[str, Any]:
    """English comment: Lightweight source planner used by orchestrator before pair generation."""
    main_text = " ".join(x for x in [source.text or "", source.instruction or "", source.response or ""] if x).strip()
    word_count = len(main_text.split())
    score = float(assessment.get("weighted_score", 0.0) or 0.0)

    if source.source_type == "instruction":
        if word_count >= 160 and score >= 4.7:
            recommended_pair_count = 2
        else:
            recommended_pair_count = 1
    elif word_count >= 450 and score >= 4.4:
        recommended_pair_count = 5
    elif word_count >= 260 and score >= 4.1:
        recommended_pair_count = 3
    elif word_count >= 140 and score >= 3.9:
        recommended_pair_count = 2
    else:
        recommended_pair_count = 1

    allowed_scenarios = list((req.selected_scenarios or []) or (get_profile(req.dpo_profile).scenario_mix.keys()))
    return {
        "source_id": source.sample_id,
        "source_type": source.source_type,
        "word_count": word_count,
        "source_quality_score": score,
        "recommended_pair_count": recommended_pair_count,
        "pair_budget_mode": req.pair_budget_mode,
        "allowed_scenarios": allowed_scenarios,
        "allowed_task_types": assessment.get("allowed_task_types", []),
        "allowed_skills": assessment.get("allowed_skills", []),
        "recommended_difficulty": assessment.get("recommended_difficulty", []),
        "risk_tags": assessment.get("risk_tags", []),
        "source_domains": assessment.get("source_domains", []),
        "planner_type": "orchestrator_lightweight_planner",
    }


def build_translation_contract(pair: Dict[str, Any]) -> Dict[str, Any]:
    """English comment: Contract passed downstream so translation preserves the DPO signal."""
    return {
        "object_type": "dpo_pair",
        "translate_as_preference_pair": True,
        "fields_to_translate": ["prompt", "chosen", "rejected"],
        "preserve_preference_axis": pair.get("preference_axis"),
        "preserve_rejected_defect_type": pair.get("rejected_defect_type"),
        "do_not_fix_rejected_answer": True,
        "keep_chosen_better_than_rejected": True,
    }


def score_dpo_pair(pair: Dict[str, Any]) -> Dict[str, Any]:
    """English comment: Deterministic DPO quality gate before translation."""
    prompt = str(pair.get("prompt", ""))
    chosen = str(pair.get("chosen", ""))
    rejected = str(pair.get("rejected", ""))
    axis = str(pair.get("preference_axis", "") or pair.get("metadata", {}).get("dpo_control", {}).get("skill", ""))
    defect = str(pair.get("rejected_defect_type", "") or pair.get("metadata", {}).get("dpo_control", {}).get("rejected_defect", ""))
    why = str(pair.get("why_chosen_is_better", ""))

    def norm(text: str) -> str:
        text = text.strip().lower()
        text = re.sub(r"[\u200c\s]+", " ", text)
        text = re.sub(r"[،,.;؛:!؟?\-–—_•*()\[\]{}\"'`]+", " ", text)
        return re.sub(r"\s+", " ", text).strip()

    def token_set(text: str) -> set[str]:
        return {t for t in norm(text).split() if len(t) > 1}

    chosen_words = len(chosen.split())
    rejected_words = len(rejected.split())
    prompt_words = len(prompt.split())
    ratio = chosen_words / max(rejected_words, 1)
    similarity = SequenceMatcher(None, norm(chosen), norm(rejected)).ratio() if chosen and rejected else 1.0
    chosen_tokens = token_set(chosen)
    rejected_tokens = token_set(rejected)
    extra_detail_ratio = len(chosen_tokens - rejected_tokens) / max(len(chosen_tokens), 1)

    reasons: List[str] = []
    if prompt_words < 3:
        reasons.append("prompt_too_short")
    if chosen_words < 7 or rejected_words < 6:
        reasons.append("answer_too_short")
    if similarity >= 0.82:
        reasons.append("chosen_rejected_too_similar")
    if ratio > 2.35:
        reasons.append("chosen_too_much_longer")
    if ratio < 0.45:
        reasons.append("chosen_too_much_shorter")
    if not why.strip():
        reasons.append("missing_why_chosen_is_better")

    if axis in {"specificity", "completeness"}:
        if extra_detail_ratio < 0.18 and ratio < 1.18:
            reasons.append("weak_specificity_signal")
    if axis == "persian_naturalness":
        awkward_markers = [
            "می باشد", "می‌باشد", "دارای", "صورت می گیرد", "صورت می‌گیرد",
            "قابل می باشد", "انجام دادن", "از لحاظ", "نسبت به اینکه",
        ]
        has_style_defect = any(x in rejected for x in awkward_markers)
        if similarity > 0.72 and not has_style_defect:
            reasons.append("weak_persian_naturalness_signal")
    if axis == "direct_answering":
        direct_starts = ("بله", "خیر", "نه", "آری", "yes", "no")
        if not chosen.strip().lower().startswith(direct_starts):
            reasons.append("chosen_not_direct")
    if axis in {"factual_accuracy", "faithfulness_to_source", "terminology_accuracy", "reasoning_quality"}:
        if similarity > 0.78 and ratio < 1.35:
            reasons.append("weak_content_preference_signal")

    length_balance = 5.0 if 0.65 <= ratio <= 1.75 else (4.0 if 0.5 <= ratio <= 2.25 else 2.7)
    similarity_score = 5.0 if similarity < 0.58 else (4.2 if similarity < 0.70 else (3.1 if similarity < 0.82 else 1.5))
    why_bonus = 0.5 if why.strip() else -0.8
    axis_purity = 4.4 if axis and defect else 3.0
    rejected_plausibility = 4.4 if 8 <= rejected_words <= 220 else 3.2
    preference_strength = max(1.0, min(5.0, 3.2 + (5.0 - similarity) * 0.22 + why_bonus))

    if axis in {"specificity", "completeness"} and extra_detail_ratio >= 0.22:
        preference_strength = min(5.0, preference_strength + 0.5)
    if axis == "persian_naturalness" and "weak_persian_naturalness_signal" in reasons:
        preference_strength = min(preference_strength, 2.8)
    if "chosen_rejected_too_similar" in reasons:
        preference_strength = min(preference_strength, 2.2)

    final_score = round((preference_strength + axis_purity + rejected_plausibility + length_balance + similarity_score) / 5.0, 2)
    hard_reasons = {
        "prompt_too_short",
        "answer_too_short",
        "chosen_rejected_too_similar",
        "weak_persian_naturalness_signal",
        "weak_specificity_signal",
        "weak_content_preference_signal",
        "missing_why_chosen_is_better",
    }
    decision = "reject" if final_score < 3.85 or any(r in hard_reasons for r in reasons) or not pair.get("validator_passed", True) else "keep"
    return {
        "preference_strength": round(preference_strength, 2),
        "axis_purity": round(axis_purity, 2),
        "rejected_plausibility": round(rejected_plausibility, 2),
        "length_balance": round(length_balance, 2),
        "similarity_score": round(similarity_score, 2),
        "chosen_rejected_similarity": round(similarity, 3),
        "extra_detail_ratio": round(extra_detail_ratio, 3),
        "final_score": final_score,
        "decision": decision,
        "reject_reasons": reasons,
    }


async def assess_source(client: httpx.AsyncClient, source: DPOSourceItem, req: RunRequest, control: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """English comment: Call DPO value assessment service for one source."""
    return await post_json(client, f"{DPO_VALUE_ASSESSMENT_URL}/assess", {**source_to_payload(source, req, control), "include_raw_model_output": req.include_dpo_raw_model_output})


async def generate_one_dpo_pair(client: httpx.AsyncClient, source: DPOSourceItem, req: RunRequest, assessment: Dict[str, Any], control: Dict[str, Any]) -> Dict[str, Any]:
    """English comment: Call DPO generation service for one controlled pair."""
    sample_payload = source_to_payload(source, req, control)
    generation_payload = {
        "sample": sample_payload,
        "assessment": {
            "decision": assessment.get("decision"),
            "recommended_strategy": assessment.get("recommended_strategy"),
            "preference_axis": control.get("skill") or assessment.get("preference_axis"),
            "recommended_rejected_defect_type": control.get("rejected_defect") or assessment.get("recommended_rejected_defect_type"),
            "confidence": assessment.get("confidence", "medium"),
            "weighted_score": assessment.get("weighted_score", 0.0),
            "proposed_generation_brief": assessment.get("proposed_generation_brief", ""),
            "reasoning": assessment.get("reasoning", ""),
            "risk_tags": assessment.get("risk_tags", []),
        },
        "n_pairs": 1,
        "include_raw_model_output": req.include_dpo_raw_model_output,
    }
    return await post_json(client, f"{GENERATE_DPO_URL}/generate", generation_payload)


async def localize_or_keep_pair(client: httpx.AsyncClient, pair: Dict[str, Any], req: RunRequest, sample_text: Optional[str]) -> Dict[str, Any]:
    """English comment: Send DPO package to translation services unless source is already target language."""
    total_start = time.perf_counter()
    translation_contract = build_translation_contract(pair)
    skip_translation = should_skip_translation(req.source_language, req.target_language, sample_text or pair.get("prompt", ""))
    if skip_translation:
        return {
            "source_pair": pair,
            "translation_contract": translation_contract,
            "translated_prompt": pair["prompt"],
            "translated_chosen": pair["chosen"],
            "translated_rejected": pair["rejected"],
            "translated_dpo_pair": {
                "prompt": pair["prompt"],
                "chosen": pair["chosen"],
                "rejected": pair["rejected"],
                "preference_axis": pair.get("preference_axis"),
                "rejected_defect_type": pair.get("rejected_defect_type"),
                "source_pair_id": pair.get("pair_id"),
                "metadata": {**pair.get("metadata", {}), "translation_contract": translation_contract},
            },
            "evaluation": {"final_decision": "keep", "translation_skipped": True, "reason": "already target language"},
            "final_decision": "keep",
            "translation_skipped": True,
            "timings": {"translation_sec": 0.0, "translation_evaluation_sec": 0.0, "localization_total_sec": elapsed_sec(total_start)},
        }

    meta = {
        "dpo_translation_contract": translation_contract,
        "dpo_pair_id": pair.get("pair_id"),
        "dpo_field_mode": "separate_fields_same_contract",
    }
    translation_start = time.perf_counter()
    translated_prompt, translated_chosen, translated_rejected = await asyncio.gather(
        post_json(client, f"{TRANSLATION_URL}/translate", {"item": {"id": pair.get("pair_id", "dpo"), "system_prompt": "", "question": pair["prompt"], "response": ""}, "metadata": {**req.metadata, **meta, "dpo_field": "prompt"}}),
        post_json(client, f"{TRANSLATION_URL}/translate", {"item": {"id": pair.get("pair_id", "dpo"), "system_prompt": "", "question": pair["chosen"], "response": ""}, "metadata": {**req.metadata, **meta, "dpo_field": "chosen"}}),
        post_json(client, f"{TRANSLATION_URL}/translate", {"item": {"id": pair.get("pair_id", "dpo"), "system_prompt": "", "question": pair["rejected"], "response": ""}, "metadata": {**req.metadata, **meta, "dpo_field": "rejected"}}),
    )
    translation_sec = elapsed_sec(translation_start)
    tp = translated_prompt["translated_item"]["question"]
    tc = translated_chosen["translated_item"]["question"]
    tr = translated_rejected["translated_item"]["question"]

    evaluation_start = time.perf_counter()
    pair_eval = await post_json(
        client,
        f"{TRANSLATION_EVALUATION_URL}/evaluate",
        {
            "mode": "instruction",
            "id": pair.get("pair_id", "dpo"),
            "english": {
                "system_prompt": "",
                "question": pair["prompt"],
                "response": json.dumps({"chosen": pair["chosen"], "rejected": pair["rejected"], "preference_axis": pair.get("preference_axis"), "rejected_defect_type": pair.get("rejected_defect_type")}, ensure_ascii=False),
            },
            "persian": {
                "system_prompt": "",
                "question": tp,
                "response": json.dumps({"chosen": tc, "rejected": tr, "preference_axis": pair.get("preference_axis"), "rejected_defect_type": pair.get("rejected_defect_type")}, ensure_ascii=False),
            },
            "subject_category": "General Knowledge",
            "task_category": "Question Answering",
        },
    )
    evaluation_sec = elapsed_sec(evaluation_start)
    return {
        "source_pair": pair,
        "translation_contract": translation_contract,
        "translated_prompt": tp,
        "translated_chosen": tc,
        "translated_rejected": tr,
        "translated_dpo_pair": {
            "prompt": tp,
            "chosen": tc,
            "rejected": tr,
            "preference_axis": pair.get("preference_axis"),
            "rejected_defect_type": pair.get("rejected_defect_type"),
            "source_pair_id": pair.get("pair_id"),
            "metadata": {**pair.get("metadata", {}), "translation_contract": translation_contract},
        },
        "evaluation": pair_eval,
        "final_decision": pair_eval.get("final_decision"),
        "translation_skipped": False,
        "timings": {"translation_sec": translation_sec, "translation_evaluation_sec": evaluation_sec, "localization_total_sec": elapsed_sec(total_start)},
    }


# ------------------------------------------------------------------
# DPO Branch (single source)
# ------------------------------------------------------------------
async def run_dpo_branch(client: httpx.AsyncClient, req: RunRequest) -> Dict[str, Any]:
    """English comment: Single-source DPO branch kept for API compatibility."""
    total_start = time.perf_counter()
    source = build_single_source(req)
    mixes = build_effective_mixes(req)
    rng = random.Random(req.random_seed)
    assessment_start = time.perf_counter()
    assessment_result = await assess_source(client, source, req)
    assessment_sec = elapsed_sec(assessment_start)
    assessment = assessment_result["assessment"]
    if assessment.get("decision") == "reject":
        return {"mode": "dpo", "final_decision": "reject", "dpo_value_assessment": assessment_result, "timings": {"dpo_assessment_sec": assessment_sec, "total_sec": elapsed_sec(total_start)}}
    planner_start = time.perf_counter()
    source_plan = build_dpo_source_plan(source, assessment, req)
    planner_sec = elapsed_sec(planner_start)
    control = sample_control_spec(req, mixes, assessment, rng)
    generation_start = time.perf_counter()
    generation = await generate_one_dpo_pair(client, source, req, assessment, control)
    generation_sec = elapsed_sec(generation_start)
    pairs = generation.get("pairs", [])
    final_pairs = []
    for pair in pairs:
        pair_scores = score_dpo_pair(pair)
        pair["dpo_judge_scores"] = pair_scores
        pair.setdefault("metadata", {})["dpo_judge_scores"] = pair_scores
        localized = await localize_or_keep_pair(client, pair, req, source.text or source.instruction or "")
        localized["timings"] = {"dpo_assessment_sec": assessment_sec, "source_planner_sec": planner_sec, "dpo_generation_sec": generation_sec, **localized.get("timings", {})}
        final_pairs.append(localized)
    keep_count = sum(1 for item in final_pairs if item.get("final_decision") == "keep")
    timings = {
        "dpo_assessment_sec": assessment_sec,
        "source_planner_sec": planner_sec,
        "dpo_generation_sec": generation_sec,
        "translation_sec": round(sum(p.get("timings", {}).get("translation_sec", 0.0) for p in final_pairs), 3),
        "translation_evaluation_sec": round(sum(p.get("timings", {}).get("translation_evaluation_sec", 0.0) for p in final_pairs), 3),
        "total_sec": elapsed_sec(total_start),
    }
    return {
        "mode": "dpo",
        "final_decision": "accept" if keep_count else "reject",
        "dpo_value_assessment": assessment_result,
        "source_plan": source_plan,
        "effective_mixes": mixes,
        "sampled_control": control,
        "generation": generation,
        "final_pairs": final_pairs,
        "pair_results": final_pairs,
        "final_persian_dpo_pairs": [item["translated_dpo_pair"] for item in final_pairs if item.get("final_decision") == "keep"],
        "keep_count": keep_count,
        "translation_skipped": any(item.get("translation_skipped") for item in final_pairs),
        "timings": timings,
    }


# ------------------------------------------------------------------
# DPO Dataset Branch
# ------------------------------------------------------------------
async def run_dpo_dataset_branch(client: httpx.AsyncClient, req: RunRequest) -> Dict[str, Any]:
    """English comment: Build DPO pairs using controlled distributions and planner-based per-source budgets."""
    total_start = time.perf_counter()
    sources = req.dpo_sources or [build_single_source(req)]
    if not sources:
        raise HTTPException(status_code=400, detail="dpo_dataset requires at least one source.")

    mixes = build_effective_mixes(req)
    target = req.target_accepted_pairs if req.max_pairs is None else min(req.target_accepted_pairs, req.max_pairs)
    max_attempts = max(target, int(target * req.oversampling_factor), len(sources))
    if req.pair_budget_mode == "auto_by_planner":
        max_attempts = max(max_attempts, len(sources) * max(1, int(req.oversampling_factor) + 1))

    semaphore = asyncio.Semaphore(req.pair_concurrency)
    timing_lock = asyncio.Lock()
    accepted_lock = asyncio.Lock()

    accepted: List[Dict[str, Any]] = []
    pair_results: List[Dict[str, Any]] = []
    rejected: List[Dict[str, Any]] = []
    assessments_cache: Dict[str, Dict[str, Any]] = {}
    source_plans: Dict[str, Dict[str, Any]] = {}
    source_accepted_counts: Dict[str, int] = {source.sample_id: 0 for source in sources}
    source_inflight_counts: Dict[str, int] = {source.sample_id: 0 for source in sources}
    assessment_locks: Dict[str, asyncio.Lock] = {source.sample_id: asyncio.Lock() for source in sources}
    counters: Dict[str, Dict[str, int]] = {
        "scenario": {}, "task_type": {}, "skill": {}, "rejected_defect": {}, "generation_mode": {}, "difficulty": {}, "style": {}, "audience": {}, "format": {}
    }
    timing_totals: Dict[str, float] = {
        "dpo_assessment_sum_sec": 0.0,
        "source_planner_sum_sec": 0.0,
        "dpo_generation_sum_sec": 0.0,
        "translation_sum_sec": 0.0,
        "translation_evaluation_sum_sec": 0.0,
        "attempt_wall_sum_sec": 0.0,
    }

    async def add_timings(items: Dict[str, float]) -> None:
        async with timing_lock:
            for key, value in items.items():
                timing_totals[key] = round(timing_totals.get(key, 0.0) + float(value or 0.0), 3)

    async def get_assessment_and_plan(source: DPOSourceItem) -> tuple[Optional[Dict[str, Any]], Optional[Dict[str, Any]], float, float]:
        """English comment: Assess and plan each source once with a per-source lock."""
        assessment_sec = 0.0
        planner_sec = 0.0
        async with assessment_locks.setdefault(source.sample_id, asyncio.Lock()):
            if source.sample_id not in assessments_cache:
                assessment_start = time.perf_counter()
                result = await assess_source(client, source, req)
                assessment_sec = elapsed_sec(assessment_start)
                assessments_cache[source.sample_id] = result
                assessment = result["assessment"]
                if assessment.get("decision") != "reject":
                    planner_start = time.perf_counter()
                    source_plans[source.sample_id] = build_dpo_source_plan(source, assessment, req)
                    planner_sec = elapsed_sec(planner_start)
            assessment = assessments_cache[source.sample_id]["assessment"]
        if assessment.get("decision") == "reject":
            return None, None, assessment_sec, planner_sec
        return assessment, source_plans.get(source.sample_id), assessment_sec, planner_sec

    def update_counters(pair: Dict[str, Any]) -> None:
        """English comment: Update distribution counters from accepted pair metadata."""
        control = pair.get("metadata", {}).get("dpo_control", {})
        mapping = {
            "scenario": control.get("scenario_type"),
            "task_type": control.get("task_type"),
            "skill": control.get("skill"),
            "rejected_defect": control.get("rejected_defect") or control.get("rejected_defect_type"),
            "generation_mode": control.get("generation_mode"),
            "difficulty": control.get("difficulty"),
            "style": control.get("tone_style") or control.get("style_register"),
            "audience": control.get("audience"),
            "format": control.get("output_format"),
        }
        for name, value in mapping.items():
            if value:
                counters[name][value] = counters[name].get(value, 0) + 1

    async def reserve_source_budget(source: DPOSourceItem, plan: Optional[Dict[str, Any]]) -> bool:
        """English comment: Prevent forced multiple accepted pairs from short sources in auto mode."""
        if req.pair_budget_mode == "force_target_exact":
            return True
        max_for_source = int((plan or {}).get("recommended_pair_count", 1) or 1)
        async with accepted_lock:
            active = source_accepted_counts.get(source.sample_id, 0) + source_inflight_counts.get(source.sample_id, 0)
            if active >= max_for_source:
                return False
            source_inflight_counts[source.sample_id] = source_inflight_counts.get(source.sample_id, 0) + 1
            return True

    async def release_source_budget(source: DPOSourceItem, accepted_pair: bool) -> None:
        if req.pair_budget_mode == "force_target_exact":
            return
        async with accepted_lock:
            source_inflight_counts[source.sample_id] = max(0, source_inflight_counts.get(source.sample_id, 0) - 1)
            if accepted_pair:
                source_accepted_counts[source.sample_id] = source_accepted_counts.get(source.sample_id, 0) + 1

    async def attempt_one(attempt_idx: int) -> None:
        """English comment: One dataset-generation attempt."""
        async with accepted_lock:
            if len(accepted) >= target:
                return
        attempt_start = time.perf_counter()
        rng = random.Random(req.random_seed + attempt_idx)
        source = sources[attempt_idx % len(sources)]
        reserved = False
        accepted_this_attempt = False
        async with semaphore:
            try:
                assessment, source_plan, assessment_sec, planner_sec = await get_assessment_and_plan(source)
                if assessment is None:
                    rejected.append({"sample_id": source.sample_id, "reason": "assessment_reject"})
                    await add_timings({"dpo_assessment_sum_sec": assessment_sec, "source_planner_sum_sec": planner_sec, "attempt_wall_sum_sec": elapsed_sec(attempt_start)})
                    return
                reserved = await reserve_source_budget(source, source_plan)
                if not reserved:
                    rejected.append({
                        "sample_id": source.sample_id,
                        "reason": "source_pair_budget_exhausted",
                        "pair_budget_mode": req.pair_budget_mode,
                        "source_plan": source_plan or {},
                    })
                    await add_timings({"dpo_assessment_sum_sec": assessment_sec, "source_planner_sum_sec": planner_sec, "attempt_wall_sum_sec": elapsed_sec(attempt_start)})
                    return

                async with accepted_lock:
                    current_accepted = len(accepted)
                control = sample_control_spec(req, mixes, assessment, rng, counters=counters, accepted_count=current_accepted)
                generation_start = time.perf_counter()
                generation = await generate_one_dpo_pair(client, source, req, assessment, control)
                generation_sec = elapsed_sec(generation_start)
                pairs = generation.get("pairs", [])
                if not pairs:
                    rejected.append({"sample_id": source.sample_id, "reason": "generation_empty", "control": control, "generation": generation})
                    await add_timings({"dpo_assessment_sum_sec": assessment_sec, "source_planner_sum_sec": planner_sec, "dpo_generation_sum_sec": generation_sec, "attempt_wall_sum_sec": elapsed_sec(attempt_start)})
                    return
                pair = pairs[0]
                dpo_scores = score_dpo_pair(pair)
                pair["dpo_judge_scores"] = dpo_scores
                pair.setdefault("metadata", {})["dpo_judge_scores"] = dpo_scores
                pair.setdefault("metadata", {})["source_plan"] = source_plan or {}
                if dpo_scores.get("decision") != "keep":
                    rejected.append({"sample_id": source.sample_id, "reason": "dpo_judge_reject", "scores": dpo_scores, "pair": pair})
                    await add_timings({"dpo_assessment_sum_sec": assessment_sec, "source_planner_sum_sec": planner_sec, "dpo_generation_sum_sec": generation_sec, "attempt_wall_sum_sec": elapsed_sec(attempt_start)})
                    return
                localized = await localize_or_keep_pair(client, pair, req, source.text or source.instruction or "")
                local_timings = localized.get("timings", {})
                pair_timing = {
                    "dpo_assessment_sec": assessment_sec,
                    "source_planner_sec": planner_sec,
                    "dpo_generation_sec": generation_sec,
                    "translation_sec": local_timings.get("translation_sec", 0.0),
                    "translation_evaluation_sec": local_timings.get("translation_evaluation_sec", 0.0),
                    "attempt_total_sec": elapsed_sec(attempt_start),
                }
                localized["timings"] = {**pair_timing, **local_timings}
                localized["source_plan"] = source_plan or {}
                localized["dpo_value_assessment"] = assessments_cache[source.sample_id]
                localized["dpo_judge_scores"] = dpo_scores
                if localized.get("final_decision") == "keep":
                    async with accepted_lock:
                        if len(accepted) < target:
                            translated_pair = localized["translated_dpo_pair"]
                            accepted.append(translated_pair)
                            pair_results.append(localized)
                            update_counters(translated_pair)
                            accepted_this_attempt = True
                        else:
                            rejected.append({"sample_id": source.sample_id, "reason": "target_already_reached", "pair": localized})
                else:
                    rejected.append({"sample_id": source.sample_id, "reason": localized.get("final_decision"), "pair": localized})
                await add_timings({
                    "dpo_assessment_sum_sec": assessment_sec,
                    "source_planner_sum_sec": planner_sec,
                    "dpo_generation_sum_sec": generation_sec,
                    "translation_sum_sec": pair_timing["translation_sec"],
                    "translation_evaluation_sec": pair_timing["translation_evaluation_sec"],
                    "attempt_wall_sum_sec": pair_timing["attempt_total_sec"],
                })
            finally:
                if reserved:
                    await release_source_budget(source, accepted_this_attempt)

    batch_size = max(1, req.pair_concurrency)
    for offset in range(0, max_attempts, batch_size):
        async with accepted_lock:
            if len(accepted) >= target:
                break
        await asyncio.gather(*(attempt_one(i) for i in range(offset, min(offset + batch_size, max_attempts))))

    visible_pairs = accepted[: req.return_pairs_limit] if req.return_pairs_limit else []
    visible_pair_results = pair_results[: req.return_pairs_limit] if req.return_pairs_limit else []
    timings = {
        **timing_totals,
        "total_sec": elapsed_sec(total_start),
    }
    capacity = sum(int(plan.get("recommended_pair_count", 1) or 1) for plan in source_plans.values())
    return {
        "mode": "dpo_dataset",
        "final_decision": "accept" if accepted else "reject",
        "profile": req.dpo_profile,
        "target_accepted_pairs": target,
        "accepted_count": len(accepted),
        "rejected_count": len(rejected),
        "attempted_count": len(accepted) + len(rejected),
        "max_attempts": max_attempts,
        "pair_concurrency": req.pair_concurrency,
        "pair_budget_mode": req.pair_budget_mode,
        "quota_aware_sampling": req.enable_quota_aware_sampling,
        "effective_mixes": mixes,
        "distribution_counters": counters,
        "source_plans": list(source_plans.values()),
        "source_pair_budget": {
            "mode": req.pair_budget_mode,
            "estimated_total_capacity": capacity,
            "accepted_by_source": source_accepted_counts,
            "inflight_by_source": source_inflight_counts,
            "note": "auto_by_planner may return fewer pairs than target when the provided sources are short or low-capacity.",
        },
        "assessment_scores": {sid: item.get("assessment", {}) for sid, item in assessments_cache.items()},
        "translation_skipped": should_skip_translation(req.source_language, req.target_language, req.text or req.instruction or ""),
        "final_persian_dpo_pairs": visible_pairs,
        "pair_results": visible_pair_results,
        "return_pairs_limit": req.return_pairs_limit,
        "rejection_preview": rejected[:50],
        "timings": timings,
    }


# ------------------------------------------------------------------
# Public Endpoints
# ------------------------------------------------------------------
@app.get("/health")
def health() -> Dict[str, Any]:
    return {
        "status": "ok",
        "service": "orchestrator",
        "version": "3.4.0-sft-book-global-selection",
        "timing_enabled": True,
        "instruction_parallel_enabled": True,
        "dpo_dataset_builder_enabled": True,
        "persian_translation_skip_enabled": True,
        "source_language_forwarding_enabled": True,
        "sft_neighbor_context_enabled": True,
        "sft_target_aware_selection": True,
        "sft_context_sufficiency_policy": True,
        "sft_book_global_selection": True,
        "sft_concept_budget": True,
        "dependencies": {
            "instruction_assessment": INSTRUCTION_ASSESSMENT_URL,
            "generate_instruction": GENERATE_INSTRUCTION_URL,
            "translation_value_assessment": TRANSLATION_VALUE_ASSESSMENT_URL,
            "translation": TRANSLATION_URL,
            "translation_evaluation": TRANSLATION_EVALUATION_URL,
            "dpo_value_assessment": DPO_VALUE_ASSESSMENT_URL,
            "generate_dpo": GENERATE_DPO_URL,
        },
    }


@app.get("/dpo/profiles")
def dpo_profiles() -> Dict[str, Any]:
    """English comment: Return available DPO profiles and Persian labels."""
    return profile_catalog()


@app.post("/select_instruction_book")
async def select_instruction_book(req: InstructionBookSelectionRequest, request: Request = None) -> Dict[str, Any]:
    if os.getenv('OPS_REQUIRE_SERVICE_AUTH', 'false').lower() == 'true':
        _ops_control.check(request.headers.get('X-Service-Token') if request else '')
    start = time.perf_counter()
    logger.info("SFT book selection START book=%s candidates=%d budget=%d", req.book_id, len(req.pairs), req.max_pairs)
    # The similarity/MMR loop is synchronous CPU work: do not block the ASGI event loop.
    selected = await asyncio.to_thread(
        _select_instruction_book_pairs,
        req.pairs,
        max_pairs=req.max_pairs,
        max_per_concept=req.max_per_concept,
    )
    logger.info("SFT book selection END book=%s selected=%d elapsed=%.2fs", req.book_id, len(selected), time.perf_counter() - start)
    selected_ids = {str(x.get("id", "")) for x in selected}
    records = []
    reason_counts: Dict[str, int] = {}
    for item in req.pairs:
        item_id = str(item.get("id", ""))
        reason = str(item.get("selection_reason") or ("selected" if item_id in selected_ids else "not_selected"))
        reason_counts[reason] = reason_counts.get(reason, 0) + 1
        records.append({
            "id": item_id,
            "selected": item_id in selected_ids,
            "reason": reason,
            "quality_score": _pair_quality_rank_score(item),
            "book_selection_score": item.get("book_selection_score"),
            "semantic_similarity": item.get("book_semantic_similarity"),
            "source_chunk_id": _pair_source_chunk_id(item),
            "target_id": _pair_target_id(item),
            "target_summary": _pair_target_summary(item),
        })
    from collections import Counter
    task_candidates = Counter(_instruction_diversity_signature(x)["task"] or "unknown" for x in req.pairs)
    task_selected = Counter(_instruction_diversity_signature(x)["task"] or "unknown" for x in selected)
    selected_question_registers = Counter(_pair_planned_register(x, "question_register") for x in selected)
    selected_answer_registers = Counter(_pair_planned_register(x, "answer_register") for x in selected)
    candidate_chunks = {_pair_source_chunk_id(x) for x in req.pairs if _pair_source_chunk_id(x)}
    selected_chunks = {_pair_source_chunk_id(x) for x in selected if _pair_source_chunk_id(x)}
    return {
        "book_id": req.book_id,
        "quality_candidate_count": len(req.pairs),
        "candidate_chunk_count": len(candidate_chunks),
        "selected_chunk_count": len(selected_chunks),
        "candidate_task_counts": dict(task_candidates),
        "selected_task_counts": dict(task_selected),
        "selected_question_register_counts": dict(selected_question_registers),
        "selected_answer_register_counts": dict(selected_answer_registers),
        "candidate_difficulty_counts": distribution(req.pairs),
        "selected_difficulty_counts": distribution(selected),
        "selected_count": len(selected),
        "max_pairs": req.max_pairs,
        "max_per_concept": req.max_per_concept,
        "reason_counts": reason_counts,
        "selection_scope": "book",
        "selection_records": records,
        "selected_pairs": selected,
    }


@app.post("/run")
async def run_pipeline(req: RunRequest, request: Request = None) -> Dict[str, Any]:
    timeout = httpx.Timeout(3600.0)
    async with httpx.AsyncClient(timeout=timeout) as client:
        if req.mode == "translation":
            return await run_translation_branch(client, req)
        if req.mode == "instruction":
            if os.getenv('OPS_REQUIRE_SERVICE_AUTH', 'false').lower() == 'true':
                _ops_control.check(request.headers.get('X-Service-Token') if request else '')
            async def service_headers(outgoing):
                outgoing.headers['X-Service-Token'] = os.getenv('OPS_SERVICE_TOKEN', '')
            client.event_hooks['request'].append(service_headers)
            if request is not None and request.headers.get('X-Operation-ID'):
                async def traced_instruction():
                    token = correlation.set({'book_id': request.headers.get('X-Book-ID', ''),
                        'job_id': request.headers.get('X-Job-ID', ''), 'chunk_id': req.chunk_id})
                    try:
                        with trace_span('sft.chunk', carrier=dict(request.headers), input=req.model_dump()):
                            async def propagate(outgoing):
                                outgoing.headers.update(propagation_headers())
                            client.event_hooks['request'].append(propagate)
                            return await run_instruction_branch(client, req)
                    finally:
                        correlation.reset(token)
                return await _ops_control.execute(request, req.model_dump(), traced_instruction)
            return await run_instruction_branch(client, req)
        if req.mode == "dpo":
            return await run_dpo_branch(client, req)
        if req.mode == "dpo_dataset":
            return await run_dpo_dataset_branch(client, req)
    raise HTTPException(status_code=400, detail="Unsupported mode.")
