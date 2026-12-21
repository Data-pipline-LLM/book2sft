import asyncio
import importlib
import sys
from pathlib import Path
from types import SimpleNamespace


def test_sft_execution_reports_only_recorded_quality(monkeypatch):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "services/sft-worker/src"))
    worker = importlib.import_module("sft_worker.worker")
    event = SimpleNamespace(chunk_id="chunk-1", payload={"request": {
        "chunk_id": "chunk-1", "mode": "instruction"}})
    monkeypatch.setattr(worker, "upload", lambda *_: {"key": "stored"})

    async def generate(_):
        return {"final_pairs": [{"selection_quality_score": 4.0},
                                {"selection_quality_score": 2.0}, {}]}

    monkeypatch.setattr(worker, "generate", generate)
    artifact, quality = asyncio.run(worker.execute(event, None, None))
    assert artifact == {"key": "stored"}
    assert quality == 3.0
