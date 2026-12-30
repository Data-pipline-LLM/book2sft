# English comments only.

import os
import time
import threading
import uuid
import asyncio
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, is_dataclass
from enum import Enum
from typing import Any, Dict, Optional

from fastapi import FastAPI, HTTPException
from pydantic import BaseModel, Field  

from api_client import Gemma4APIClient
from generate_instruction import InstructionGenerator
from diversity_engine import AttributeInjector  # ← ADD this import
from models import AssessmentResult, Decision, DocumentChunk, Layer2Scores
from services.ops_telemetry import configure as configure_tracing, traced_model, TelemetryMiddleware
configure_tracing('sft-generator')


app = FastAPI(title="Generate Instruction API", version="1.7.0-speed-optimized")
app.add_middleware(TelemetryMiddleware)
from services.ops_control import ServiceTokenMiddleware
app.add_middleware(ServiceTokenMiddleware)


_GLOBAL_LLM_LIMIT = max(1, int(os.getenv("SFT_GENERATION_GLOBAL_LLM_CONCURRENCY", "64")))
_GLOBAL_LLM_SEMAPHORE = threading.BoundedSemaphore(_GLOBAL_LLM_LIMIT)

# Use a dedicated, bounded execution pool for slow /generate requests. Starlette's
# shared worker pool remains available for unrelated sync endpoints and middleware.
_GENERATOR_WORKERS = max(1, int(os.getenv("SFT_GENERATOR_WORKERS", "40")))
_GENERATOR_MAX_QUEUE = max(0, int(os.getenv("SFT_GENERATOR_MAX_QUEUE", "1024")))
_GENERATOR_POOL = ThreadPoolExecutor(
    max_workers=_GENERATOR_WORKERS,
    thread_name_prefix="sft-generate-request",
)
_COUNTER_LOCK = threading.Lock()
_GENERATOR_COUNTERS: Dict[str, Any] = {
    "active": 0,
    "queued": 0,
    "total_accepted": 0,
    "total_rejected": 0,
    "total_completed": 0,
    "total_failed": 0,
    "queue_wait_sec_sum": 0.0,
    "execution_sec_sum": 0.0,
    "last_error_type": None,
}
_LLM_COUNTERS: Dict[str, int] = {
    "active": 0,
    "waiting": 0,
    "total_completed": 0,
    "total_failed": 0,
}


def _generation_metrics() -> Dict[str, Any]:
    """In-process counters, without exposing prompts or service credentials."""
    with _COUNTER_LOCK:
        return {
            "generator": {
                **_GENERATOR_COUNTERS,
                "worker_capacity": _GENERATOR_WORKERS,
                "queue_capacity": _GENERATOR_MAX_QUEUE,
            },
            "llm_calls": {
                **_LLM_COUNTERS,
                "capacity": _GLOBAL_LLM_LIMIT,
            },
        }


class ConcurrencyLimitedModel:
    """Process-wide limiter around the underlying vLLM client."""

    def __init__(self, inner: Gemma4APIClient):
        self.inner = traced_model(inner)

    def generate(self, *args: Any, **kwargs: Any) -> str:
        with _COUNTER_LOCK:
            _LLM_COUNTERS["waiting"] += 1
        _GLOBAL_LLM_SEMAPHORE.acquire()
        with _COUNTER_LOCK:
            _LLM_COUNTERS["waiting"] -= 1
            _LLM_COUNTERS["active"] += 1
        failed = False
        try:
            return self.inner.generate(*args, **kwargs)
        except BaseException:
            failed = True
            raise
        finally:
            with _COUNTER_LOCK:
                _LLM_COUNTERS["active"] -= 1
                _LLM_COUNTERS["total_failed" if failed else "total_completed"] += 1
            _GLOBAL_LLM_SEMAPHORE.release()


def _execute_generation(req: "GenerateRequest", queued_at: float) -> Dict[str, Any]:
    """Run the existing synchronous generator in a dedicated worker thread."""
    started_at = time.monotonic()
    with _COUNTER_LOCK:
        _GENERATOR_COUNTERS["queued"] -= 1
        _GENERATOR_COUNTERS["active"] += 1
        _GENERATOR_COUNTERS["queue_wait_sec_sum"] += started_at - queued_at

    failed_type = None
    try:
        return _generate_sync(req)
    except BaseException as exc:
        failed_type = type(exc).__name__
        raise
    finally:
        with _COUNTER_LOCK:
            _GENERATOR_COUNTERS["active"] -= 1
            _GENERATOR_COUNTERS["execution_sec_sum"] += time.monotonic() - started_at
            if failed_type:
                _GENERATOR_COUNTERS["total_failed"] += 1
                _GENERATOR_COUNTERS["last_error_type"] = failed_type
            else:
                _GENERATOR_COUNTERS["total_completed"] += 1



_TELEMETRY_RUNS: Dict[str, Dict[str, Any]] = {}
_TELEMETRY_LOCK = threading.Lock()
_TELEMETRY_MAX_RUNS = 1000


def _save_telemetry(run_id: str, payload: Dict[str, Any]) -> None:
    snapshot = {**payload, "run_id": run_id, "updated_at_unix": time.time()}
    with _TELEMETRY_LOCK:
        _TELEMETRY_RUNS[run_id] = snapshot
        if len(_TELEMETRY_RUNS) > _TELEMETRY_MAX_RUNS:
            oldest = sorted(
                _TELEMETRY_RUNS.items(),
                key=lambda item: float(item[1].get("updated_at_unix", 0.0)),
            )[: len(_TELEMETRY_RUNS) - _TELEMETRY_MAX_RUNS]
            for key, _ in oldest:
                _TELEMETRY_RUNS.pop(key, None)


class GenerateRequest(BaseModel):
    chunk: Dict[str, Any]
    assessment: Dict[str, Any]
    num_variations_per_task: int = Field(default=1, ge=1, le=5)
    source_language: str = "auto"
    target_language: str = "fa"
    metadata: Dict[str, Any] = Field(default_factory=dict)
    anchor_text: str = ""
    generation_context: str = ""
    context_metadata: Dict[str, Any] = Field(default_factory=dict)
    standalone_sft: bool = True
    telemetry_run_id: Optional[str] = None

def to_jsonable(obj: Any) -> Any:
    """Convert dataclasses and enums to JSON-safe objects."""
    if is_dataclass(obj):
        return {k: to_jsonable(v) for k, v in asdict(obj).items()}

    if isinstance(obj, Enum):
        return obj.value

    if isinstance(obj, list):
        return [to_jsonable(v) for v in obj]

    if isinstance(obj, dict):
        return {k: to_jsonable(v) for k, v in obj.items()}

    return obj


def build_model_client() -> Optional[Any]:
    """Build the vLLM client unless mock mode is enabled."""
    if os.getenv("USE_MOCK_MODEL", "1") == "1":
        return None

    client = Gemma4APIClient(
        base_url=os.getenv("VLLM_BASE_URL", "http://192.168.130.206:8000/v1"),
        api_key=os.getenv("VLLM_API_KEY", "EMPTY"),
        model_name=os.getenv("VLLM_MODEL_NAME", "google/gemma-3-27b-it"),
        temperature=float(os.getenv("SFT_GENERATION_TEMPERATURE", "0.45")),
        max_tokens=int(os.getenv("SFT_GENERATION_MAX_TOKENS", "4096")),
        timeout=max(1, int(os.getenv("SFT_LLM_RPC_TIMEOUT", os.getenv("REQUEST_TIMEOUT_SEC", "600")))),
    )
    return ConcurrencyLimitedModel(client)


def build_chunk(data: Dict[str, Any]) -> DocumentChunk:
    """Build a DocumentChunk from JSON input."""
    content = data.get("content", "")

    return DocumentChunk(
        chunk_id=data.get("chunk_id", "chunk_0000"),
        source_file=data.get("source_file", "api_input"),
        content=content,
        chunk_index=int(data.get("chunk_index", 0)),
        total_chunks=int(data.get("total_chunks", 1)),
        word_count=int(data.get("word_count") or len(content.split())),
        char_count=int(data.get("char_count") or len(content)),
        metadata=data.get("metadata", {}),
    )


def build_assessment(data: Dict[str, Any]) -> AssessmentResult:
    """Build an AssessmentResult from JSON input."""
    score_data = data.get("layer2_scores")
    scores = None

    if isinstance(score_data, dict):
        scores = Layer2Scores(
            information_density=float(score_data.get("information_density", 0.0)),
            conceptual_richness=float(score_data.get("conceptual_richness", 0.0)),
            explanatory_potential=float(score_data.get("explanatory_potential", 0.0)),
            factual_groundedness=float(score_data.get("factual_groundedness", 0.0)),
            task_suitability=float(score_data.get("task_suitability", 0.0)),
        )

    return AssessmentResult(
        chunk_id=data.get("chunk_id", "chunk_0000"),
        decision=Decision(data.get("decision", Decision.REJECT.value)),
        confidence=data.get("confidence", "medium"),
        layer1_passed=bool(data.get("layer1_passed", False)),
        layer1_checks=data.get("layer1_checks", {}),
        layer2_scores=scores,
        suggested_tasks=data.get("suggested_tasks", []),
        reasoning=data.get("reasoning", ""),
        processed_at=data.get("processed_at", ""),
    )


# ← REPLACE the old global generator with a factory function
def build_generator(
    num_variations: int = 1,
    forced_tasks: Optional[list] = None,
    default_temp: Optional[float] = None,
    max_tokens: int = 2200,
    source_language: str = "auto",
    target_language: str = "fa",
    max_semantic_targets: int = 4,
    planner_max_tokens: int = 1200,
    target_generation_concurrency: int = 4,
    progress_callback: Optional[Any] = None,
) -> InstructionGenerator:
    """Build an InstructionGenerator with diversity engine and optional overrides."""
    return InstructionGenerator(
        model_wrapper=build_model_client(),
        diversity_engine=AttributeInjector(),
        num_variations_per_task=num_variations,
        forced_tasks=forced_tasks,
        default_temp=default_temp,
        max_tokens=max_tokens,
        source_language=source_language,
        target_language=target_language,
        max_semantic_targets=max_semantic_targets,
        planner_max_tokens=planner_max_tokens,
        target_generation_concurrency=target_generation_concurrency,
        progress_callback=progress_callback,
    )


@app.get("/health")
async def health() -> Dict[str, Any]:
    """Return service health status."""
    return {
        "status": "ok",
        "service": "generate_instruction",
        "version": "1.7.0-speed-optimized",
        "diversity_enabled": True,
        "language_aware_generation": True,
        "generation_retry": True,
        "source_aware_tasking": True,
        "task_selection_policy": os.getenv("SFT_TASK_SELECTION_POLICY", "source_balanced"),
        "task_fidelity_guard": os.getenv("SFT_TASK_FIDELITY_GUARD", "1") != "0",
        "task_specific_reasoning_preservation": True,
        "candidate_semantic_dedup": True,
        "semantic_target_planner": True,
        "neighbor_context_support": True,
        "standalone_instruction_guard": True,
        "grounded_longform_answers": True,
        "source_verified_answer_plan": True,
        "telemetry_polling": True,
        "parallel_target_generation": True,
        "global_llm_concurrency": _GLOBAL_LLM_LIMIT,
        "generation_runtime": _generation_metrics(),
        "unified_semantic_planner_enabled": os.getenv("SFT_UNIFIED_SEMANTIC_PLANNING", "1") != "0",
        "semantic_task_critic_enabled": os.getenv("SFT_SEMANTIC_TASK_CRITIC", "0").lower() in ("1", "true", "yes", "on"),
        "semantic_task_critic_candidates": int(os.getenv("SFT_TASK_CRITIC_CANDIDATES", "6")),
        "planner_max_tokens": int(os.getenv("SFT_PLANNER_MAX_TOKENS", "1200")),
        "max_semantic_targets": int(os.getenv("SFT_MAX_SEMANTIC_TARGETS", "12")),
        "planner_targets_per_call": max(1, min(4, int(os.getenv("SFT_PLANNER_TARGETS_PER_CALL", "4")))),
        "planner_tokens_per_call": max(512, int(os.getenv("SFT_PLANNER_TOKENS_PER_CALL", "5000"))),
        "llm_request_timeout_sec": max(1, int(os.getenv("SFT_LLM_RPC_TIMEOUT", os.getenv("REQUEST_TIMEOUT_SEC", "600")))),
        "target_generation_concurrency": int(os.getenv("SFT_TARGET_GENERATION_CONCURRENCY", "4")),
    }


@app.get("/telemetry/{run_id}")
async def get_telemetry(run_id: str) -> Dict[str, Any]:
    """Return the latest in-memory telemetry snapshot for an active/recent run."""
    with _TELEMETRY_LOCK:
        snapshot = _TELEMETRY_RUNS.get(run_id)
        if snapshot is None:
            return {"run_id": run_id, "status": "not_found"}
        return to_jsonable(dict(snapshot))


@app.get("/internal/generation-metrics")
async def generation_metrics() -> Dict[str, Any]:
    """Live request/LLM counters; protected by existing service middleware."""
    return _generation_metrics()


@app.post("/generate")
async def generate(req: GenerateRequest) -> Dict[str, Any]:
    """Admit work without blocking FastAPI's event loop or shared threadpool."""
    queued_at = time.monotonic()
    with _COUNTER_LOCK:
        in_flight = _GENERATOR_COUNTERS["queued"] + _GENERATOR_COUNTERS["active"]
        if in_flight >= _GENERATOR_WORKERS + _GENERATOR_MAX_QUEUE:
            _GENERATOR_COUNTERS["total_rejected"] += 1
            raise HTTPException(status_code=503, detail="generator request queue full")
        _GENERATOR_COUNTERS["queued"] += 1
        _GENERATOR_COUNTERS["total_accepted"] += 1

    try:
        future = asyncio.get_running_loop().run_in_executor(
            _GENERATOR_POOL, _execute_generation, req, queued_at,
        )
    except BaseException:
        with _COUNTER_LOCK:
            _GENERATOR_COUNTERS["queued"] -= 1
            _GENERATOR_COUNTERS["total_accepted"] -= 1
        raise
    # A disconnected HTTP client must not leave a worker's accounting stuck.
    # Underlying synchronous generation finishes independently as before.
    return await asyncio.shield(future)


def _generate_sync(req: GenerateRequest) -> Dict[str, Any]:
    """Existing SFT generation semantics; executed by the dedicated pool."""
    chunk = build_chunk(req.chunk)
    assessment = build_assessment(req.assessment)

    # Extract user overrides from metadata
    forced_tasks = req.metadata.get("forced_task_types")
    gen_temp = req.metadata.get("gen_temperature", float(os.getenv("SFT_GENERATION_TEMPERATURE", "0.45")))
    max_tokens = req.metadata.get("max_tokens", int(os.getenv("SFT_GENERATION_MAX_TOKENS", "4096")))
    max_semantic_targets = int(req.metadata.get(
        "max_semantic_targets",
        os.getenv("SFT_MAX_SEMANTIC_TARGETS", "12"),
    ))
    planner_max_tokens = int(req.metadata.get(
        "planner_max_tokens",
        os.getenv("SFT_PLANNER_MAX_TOKENS", "1200"),
    ))
    target_generation_concurrency = int(req.metadata.get(
        "target_generation_concurrency",
        os.getenv("SFT_TARGET_GENERATION_CONCURRENCY", "4"),
    ))

    run_id = (req.telemetry_run_id or "").strip() or str(uuid.uuid4())
    _save_telemetry(run_id, {
        "status": "running",
        "progress": {"stage": "initializing", "completed": 0, "total": 0, "percent": 0.0},
        "timings": {},
        "metrics": {
            "chunk_id": chunk.chunk_id,
            "max_semantic_targets": max_semantic_targets,
            "planner_max_tokens": planner_max_tokens,
            "target_generation_concurrency": target_generation_concurrency,
            "global_llm_concurrency": _GLOBAL_LLM_LIMIT,
        },
    })

    def progress_callback(snapshot: Dict[str, Any]) -> None:
        _save_telemetry(run_id, {"status": "running", **snapshot})

    generator = build_generator(
        num_variations=req.num_variations_per_task,
        forced_tasks=forced_tasks,
        default_temp=gen_temp,
        max_tokens=max_tokens,
        source_language=req.source_language,
        target_language=req.target_language,
        max_semantic_targets=max_semantic_targets,
        planner_max_tokens=planner_max_tokens,
        target_generation_concurrency=target_generation_concurrency,
        progress_callback=progress_callback,
    )
    try:
        pairs = generator.generate(
            chunk,
            assessment,
            anchor_text=req.anchor_text or chunk.content,
            generation_context=req.generation_context or chunk.content,
            context_metadata=req.context_metadata,
            standalone_sft=req.standalone_sft,
        )
    except Exception as exc:
        _save_telemetry(run_id, {
            "status": "failed",
            "error": {"type": type(exc).__name__, "message": str(exc)},
            "progress": to_jsonable(generator.last_progress),
            "timings": to_jsonable(generator.last_timings),
            "metrics": to_jsonable(generator.last_metrics),
        })
        raise

    _save_telemetry(run_id, {
        "status": "completed",
        "progress": to_jsonable(generator.last_progress),
        "timings": to_jsonable(generator.last_timings),
        "metrics": to_jsonable(generator.last_metrics),
    })

    return {
        "count": len(pairs),
        "pairs": [to_jsonable(pair) for pair in pairs],
        # Persist enough evidence to distinguish model-format, parser,
        # language, and groundedness failures without logging source text.
        "diagnostics": to_jsonable(generator.last_diagnostics),
        "generation_language": generator.generation_language,
        "telemetry_run_id": run_id,
        "telemetry_url": f"/telemetry/{run_id}",
        "telemetry": {
            "timings": to_jsonable(generator.last_timings),
            "metrics": to_jsonable(generator.last_metrics),
            "progress": to_jsonable(generator.last_progress),
        },
    }
