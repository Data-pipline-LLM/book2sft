import hashlib
from pathlib import Path

import httpx
import pytest

from tools.migration.live_llm_e2e import check_config, run


def test_config_check_is_offline_and_catches_placeholders(tmp_path):
    values = {
        "ocr-worker": "OCR_ADDRESS=https://ocr.example.test\nOCR_API_KEY=test-key\n",
        "chunker-worker": "CHUNKER_LLM_MODEL=model\n",
        "sft-worker": "VLLM_MODEL_NAME=model\nUSE_MOCK_MODEL=0\n",
        "llm-caller": "LLM_BASE_URL=http://llm/v1\n",
        "ops-api": "OPS_ENGINE=rabbit\nOPS_DATABASE_URL=postgresql+asyncpg://book2sft:db-secret@postgres/book2sft\n",
        "tracker": "TRACKER_DATABASE_URL=postgresql+asyncpg://book2sft:db-secret@postgres/book2sft\n",
    }
    (tmp_path / "infra.env").write_text(
        "MINIO_ROOT_USER=test-user\nMINIO_ROOT_PASSWORD=test-secret\n"
        "POSTGRES_USER=book2sft\nPOSTGRES_PASSWORD=db-secret\nPOSTGRES_DB=book2sft\n"
        "RABBITMQ_USER=book2sft\nRABBITMQ_PASSWORD=broker-secret\n"
    )
    for service in (
        "ops-api",
        "tracker",
        "ocr-worker",
        "chunker-worker",
        "sft-worker",
        "review",
        "publish",
        "llm-caller",
    ):
        text = values.get(service, "")
        text += "RABBITMQ_URL=amqp://book2sft:broker-secret@rabbitmq:5672/\n"
        if service not in {"publish", "llm-caller"}:
            text += "OPS_S3_BUCKET=book2sft\n"
        if service not in {"ops-api", "llm-caller"}:
            text += "OPS_SERVICE_TOKEN=test-token\n"
        if service not in {"publish", "llm-caller"}:
            text += "AWS_ACCESS_KEY_ID=test-user\nAWS_SECRET_ACCESS_KEY=test-secret\n"
        (tmp_path / f"{service}.env").write_text(text)
    check_config(tmp_path)
    (tmp_path / "ops-api.env").write_text(
        (tmp_path / "ops-api.env").read_text().replace("db-secret", "wrong-secret")
    )
    with pytest.raises(ValueError, match="ops-api.env OPS_DATABASE_URL"):
        check_config(tmp_path)
    (tmp_path / "ops-api.env").write_text(
        (tmp_path / "ops-api.env").read_text().replace("wrong-secret", "db-secret")
    )
    caller_path = tmp_path / "llm-caller.env"
    caller_path.write_text(
        caller_path.read_text().replace(
            "LLM_BASE_URL=http://llm/v1",
            "LLM_CHUNKER_BASE_URL=http://text/v1\n"
            "LLM_SFT_BASE_URL=http://sft/v1",
        )
    )
    check_config(tmp_path)
    caller_path.write_text(
        caller_path.read_text().replace("LLM_SFT_BASE_URL=http://sft/v1", "")
    )
    with pytest.raises(ValueError, match="LLM_SFT_BASE_URL"):
        check_config(tmp_path)
    caller_path.write_text(
        values["llm-caller"]
        + "RABBITMQ_URL=amqp://book2sft:broker-secret@rabbitmq:5672/\n"
    )
    (tmp_path / "publish.env").write_text(
        (tmp_path / "publish.env").read_text().replace("broker-secret", "wrong-secret")
    )
    with pytest.raises(ValueError, match="publish.env RABBITMQ_URL"):
        check_config(tmp_path)
    (tmp_path / "publish.env").write_text(
        (tmp_path / "publish.env").read_text().replace("wrong-secret", "broker-secret")
    )
    (tmp_path / "review.env").write_text(
        (tmp_path / "review.env").read_text().replace("test-secret", "wrong-secret")
    )
    with pytest.raises(ValueError, match="review.env AWS_SECRET_ACCESS_KEY"):
        check_config(tmp_path)
    (tmp_path / "review.env").write_text(
        (tmp_path / "review.env").read_text().replace("wrong-secret", "test-secret")
    )
    (tmp_path / "ocr-worker.env").write_text(
        values["ocr-worker"].replace("test-key", "replace-me")
        + "RABBITMQ_URL=amqp://book2sft:broker-secret@rabbitmq:5672/\n"
        + "OPS_S3_BUCKET=book2sft\nOPS_SERVICE_TOKEN=test-token\n"
        + "AWS_ACCESS_KEY_ID=test-user\nAWS_SECRET_ACCESS_KEY=test-secret\n"
    )
    with pytest.raises(ValueError, match="OCR_API_KEY"):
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
                        {"name": name, "status": "completed", "started": 1, "ended": 3}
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
    assert result["stage_seconds"]["ocr"] == 2
