# English comments only.

import os
from dataclasses import asdict, is_dataclass
from enum import Enum
from typing import Any, Dict, Optional

from fastapi import FastAPI
from pydantic import BaseModel, Field

from api_client import Gemma4APIClient
from instruction_value_assessment import InstructionValueAssessor
from models import DocumentChunk
from services.ops_telemetry import configure as configure_tracing, traced_model, TelemetryMiddleware
configure_tracing('sft-assessment')


app = FastAPI(title="Instruction Value Assessment API", version="1.1.0-sft-value")
app.add_middleware(TelemetryMiddleware)
from services.ops_control import ServiceTokenMiddleware
app.add_middleware(ServiceTokenMiddleware)


class ChunkRequest(BaseModel):
    chunk_id: str = Field(default="chunk_0000")
    source_file: str = Field(default="api_input")
    content: str
    supporting_context: str = Field(default="", max_length=16000)
    chunk_index: int = 0
    total_chunks: int = 1
    metadata: Dict[str, Any] = Field(default_factory=dict)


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


def build_model_client() -> Optional[Gemma4APIClient]:
    """Build the vLLM client unless mock mode is enabled."""
    if os.getenv("USE_MOCK_MODEL", "1") == "1":
        return None

    return traced_model(Gemma4APIClient(
        base_url=os.getenv("VLLM_BASE_URL", "http://192.168.130.206:8000/v1"),
        api_key=os.getenv("VLLM_API_KEY", "EMPTY"),
        model_name=os.getenv("VLLM_MODEL_NAME", "google/gemma-3-27b-it"),
        temperature=0.3,
        max_tokens=800,
        timeout=max(1, int(os.getenv("SFT_LLM_RPC_TIMEOUT", os.getenv("REQUEST_TIMEOUT_SEC", "600")))),
    ))


def build_assessor() -> InstructionValueAssessor:
    """Build a request-local assessor so telemetry is concurrency-safe."""
    return InstructionValueAssessor(model_wrapper=build_model_client())


@app.get("/health")
def health() -> Dict[str, Any]:
    """Return service health status."""
    return {
        "status": "ok",
        "service": "instruction_value_assessment",
        "version": "1.1.0-sft-value",
        "low_value_frontmatter_filter": True,
    }


@app.post("/assess")
def assess(req: ChunkRequest) -> Dict[str, Any]:
    """Assess whether a chunk is useful for instruction generation."""
    chunk = DocumentChunk(
        chunk_id=req.chunk_id,
        source_file=req.source_file,
        content=req.content,
        chunk_index=req.chunk_index,
        total_chunks=req.total_chunks,
        word_count=len(req.content.split()),
        char_count=len(req.content),
        metadata=req.metadata,
    )

    assessor = build_assessor()
    result = assessor.assess(chunk, req.supporting_context)

    return {
        "chunk": to_jsonable(chunk),
        "assessment": to_jsonable(result),
        "telemetry": {
            "timings": to_jsonable(assessor.last_timings),
            "metrics": to_jsonable(assessor.last_metrics),
        },
    }
