import asyncio
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from sft_worker import local


def test_instruction_branch_runs_embedded_assessor_without_service_http(monkeypatch):
    monkeypatch.setenv("VLLM_BASE_URL", "http://llm/v1")
    monkeypatch.setenv("VLLM_MODEL_NAME", "model")
    monkeypatch.setenv("USE_MOCK_MODEL", "0")
    from services.instruction_value_assessment import app as assessment

    seen = []

    def reject(request):
        seen.append(request.content)
        return {
            "chunk": {"content": request.content},
            "assessment": {"decision": "reject"},
            "telemetry": {},
        }

    monkeypatch.setattr(assessment, "assess", reject)

    async def run():
        loop = asyncio.get_running_loop()

        def tick():
            loop.call_later(0.01, tick)

        tick()
        return await local.generate(
            {"mode": "instruction", "chunk_id": "c", "text": "source"}
        )

    result = asyncio.run(run())
    assert result["final_decision"] == "reject"
    assert seen == ["source"]


def test_sft_requires_real_llm_configuration(monkeypatch):
    monkeypatch.delenv("VLLM_BASE_URL", raising=False)
    with pytest.raises(ValueError, match="VLLM_BASE_URL"):
        asyncio.run(local.generate({"mode": "instruction"}))


def test_embedded_instruction_generation_and_evaluation(monkeypatch):
    monkeypatch.setenv("VLLM_BASE_URL", "http://llm/v1")
    monkeypatch.setenv("VLLM_MODEL_NAME", "model")
    monkeypatch.setenv("USE_MOCK_MODEL", "0")
    from services.instruction_value_assessment import app as assessment
    from services.generate_instruction import app as generation
    from services.translation_evaluation import app as evaluation

    monkeypatch.setattr(
        assessment,
        "assess",
        lambda req: {
            "chunk": {"chunk_id": req.chunk_id, "content": req.content},
            "assessment": {"decision": "accept"},
            "telemetry": {},
        },
    )
    monkeypatch.setattr(
        generation,
        "generate",
        lambda req: {
            "pairs": [
                {
                    "pair_id": "p1",
                    "instruction": "پرسش چیست؟",
                    "response": "پاسخ این است.",
                    "source_text": "پاسخ این است.",
                    "task_type": "factual_qa",
                }
            ],
            "telemetry": {},
        },
    )

    async def accept(req, request=None):
        return {
            "final_decision": "accept",
            "final_score": 4,
            "selection_quality_score": 4,
        }

    monkeypatch.setattr(evaluation, "evaluate", accept)

    async def run():
        loop = asyncio.get_running_loop()

        def tick():
            loop.call_later(0.01, tick)

        tick()
        return await local.generate(
            {
                "mode": "instruction",
                "chunk_id": "c",
                "text": "پاسخ این است.",
                "source_language": "fa",
                "target_language": "fa",
                "max_pairs": 1,
            }
        )

    result = asyncio.run(run())
    assert result["final_decision"] == "accept"
    assert len(result["selected_final_pairs"]) == 1
