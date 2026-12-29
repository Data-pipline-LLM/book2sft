"""Run the supplied instruction pipeline in process; only model calls leave the worker."""

import asyncio
import inspect
import os
import sys
from pathlib import Path

VENDOR = Path(__file__).with_name("vendor")
sys.path.insert(0, str(VENDOR))
import services

if str(VENDOR / "services") not in services.__path__:
    services.__path__.insert(0, str(VENDOR / "services"))


async def generate(payload: dict) -> dict:
    if not os.getenv("VLLM_BASE_URL") or not os.getenv("VLLM_MODEL_NAME"):
        raise ValueError("VLLM_BASE_URL and VLLM_MODEL_NAME are required")
    if os.getenv("USE_MOCK_MODEL") != "0":
        raise ValueError("USE_MOCK_MODEL=0 is required in the SFT worker")

    from services.orchestrator import app as orchestrator

    async def dispatch(_client, url: str, data: dict) -> dict:
        if url.endswith("/assess"):
            from services.instruction_value_assessment import app as assessment

            return await asyncio.to_thread(
                assessment.assess, assessment.ChunkRequest.model_validate(data)
            )
        if url.endswith("/generate"):
            from services.generate_instruction import app as generation

            request = generation.GenerateRequest.model_validate(data)
            if inspect.iscoroutinefunction(generation.generate):
                return await generation.generate(request)
            return await asyncio.to_thread(generation.generate, request)
        if url.endswith("/translate"):
            from services.translation import app as translation

            return await translation.translate(
                translation.TranslateRequest.model_validate(data)
            )
        if url.endswith("/evaluate"):
            from services.translation_evaluation import app as evaluation

            return await evaluation.evaluate(
                evaluation.EvaluateRequest.model_validate(data)
            )
        raise ValueError(f"unsupported local SFT stage: {url}")

    orchestrator.post_json = dispatch
    request = orchestrator.RunRequest.model_validate(payload)
    if request.mode != "instruction":
        raise ValueError("SFT worker only supports instruction mode")
    return await orchestrator.run_instruction_branch(None, request)


async def select_book(payload: dict) -> dict:
    from services.orchestrator import app as orchestrator

    request = orchestrator.InstructionBookSelectionRequest.model_validate(payload)
    return await orchestrator.select_instruction_book(request)
