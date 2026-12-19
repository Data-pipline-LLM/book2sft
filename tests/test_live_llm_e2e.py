import hashlib
from pathlib import Path

import httpx
import pytest

from tools.migration.live_llm_e2e import check_config, run


def test_config_check_is_offline_and_catches_placeholders(tmp_path):
    values = {
        "ocr-worker": "OCR_LLM_URL=http://llm/v1/chat/completions\nOCR_LLM_MODEL=vision\n",
        "chunker-worker": "CHUNKER_LLM_URL=http://llm/v1/chat/completions\nCHUNKER_LLM_MODEL=model\n",
        "sft-worker": "VLLM_BASE_URL=http://llm/v1\nVLLM_MODEL_NAME=model\nUSE_MOCK_MODEL=0\n",
        "ops-api": "OPS_ENGINE=rabbit\n",
    }
    for service in (
        "ops-api",
        "tracker",
        "ocr-worker",
        "chunker-worker",
        "sft-worker",
        "review",
        "publish",
    ):
        text = values.get(service, "") + "OPS_S3_BUCKET=book2sft\n"
        if service != "ops-api":
            text += "OPS_SERVICE_TOKEN=test-token\n"
        (tmp_path / f"{service}.env").write_text(text)
    check_config(tmp_path)
    (tmp_path / "ocr-worker.env").write_text(
        values["ocr-worker"].replace("vision", "replace-me")
        + "OPS_S3_BUCKET=book2sft\nOPS_SERVICE_TOKEN=test-token\n"
    )
    with pytest.raises(ValueError, match="OCR_LLM_MODEL"):
        check_config(tmp_path)


def test_real_run_checks_fanin_and_download_checksum(tmp_path):
    pdf = tmp_path / "book.pdf"
    pdf.write_bytes(b"%PDF-1.4\n%%EOF")
    dataset = b'{"instruction":"question","response":"answer"}\n'
    sha = hashlib.sha256(dataset).hexdigest()

    def respond(request):
        path = request.url.path
        if path == "/v1/jobs":
            return httpx.Response(202, json={"job_id": "j"})
        if path == "/v1/ops/jobs/j":
            return httpx.Response(200, json={"status": "completed"})
        if path.endswith("/stages"):
            return httpx.Response(
                200,
                json={
                    "items": [
                        {"name": name, "status": "completed"}
                        for name in ("ocr", "chunker", "sft", "review", "publish")
                    ]
                },
            )
        if path.endswith("/chunks"):
            return httpx.Response(
                200, json={"items": [{"status": "completed"}], "next_cursor": None}
            )
        if path.endswith("/sft_pairs.jsonl"):
            return httpx.Response(
                200, content=dataset, headers={"X-Content-SHA256": sha}
            )
        raise AssertionError(path)

    with httpx.Client(
        transport=httpx.MockTransport(respond), base_url="http://test"
    ) as client:
        result = run(client, pdf, 10, 0)
    assert result["chunks"] == result["pairs"] == 1
    assert result["dataset_sha256"] == sha
