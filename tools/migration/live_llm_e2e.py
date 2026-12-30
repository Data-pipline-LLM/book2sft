"""Check worker configuration, then exercise a real PDF through the public stack."""

import argparse
import hashlib
import time
import uuid
from pathlib import Path
from urllib.parse import unquote, urlsplit

import httpx


REQUIRED = {
    "ocr-worker": ("OCR_ADDRESS", "OCR_API_KEY"),
    "chunker-worker": ("CHUNKER_LLM_MODEL",),
    "sft-worker": ("VLLM_MODEL_NAME", "USE_MOCK_MODEL"),
    "ops-api": ("OPS_ENGINE",),
}
STORAGE_SERVICES = (
    "ops-api",
    "tracker",
    "ocr-worker",
    "chunker-worker",
    "sft-worker",
    "review",
)
TOKEN_SERVICES = (
    "tracker",
    "ocr-worker",
    "chunker-worker",
    "sft-worker",
    "review",
    "publish",
)


def read_env(path: Path) -> dict[str, str]:
    if not path.is_file():
        raise ValueError(f"missing service env file: {path}")
    result = {}
    for line in path.read_text().splitlines():
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            key, value = line.split("=", 1)
            result[key.strip()] = value.strip().strip("\"'")
    return result


def check_config(env_dir: Path) -> None:
    names = set(REQUIRED) | set(STORAGE_SERVICES) | set(TOKEN_SERVICES) | {"llm-caller"}
    configs = {name: read_env(env_dir / f"{name}.env") for name in names}
    infra = read_env(env_dir / "infra.env")
    for service, key in (
        ("ops-api", "OPS_DATABASE_URL"),
        ("tracker", "TRACKER_DATABASE_URL"),
    ):
        database = urlsplit(configs[service].get(key, ""))
        if (
            unquote(database.username or "") != infra.get("POSTGRES_USER")
            or unquote(database.password or "") != infra.get("POSTGRES_PASSWORD")
            or database.hostname != "postgres"
            or database.path.lstrip("/") != infra.get("POSTGRES_DB")
        ):
            raise ValueError(f"{service}.env {key} must match infra.env PostgreSQL settings")
    for service in TOKEN_SERVICES + ("ops-api", "llm-caller"):
        broker = urlsplit(configs[service].get("RABBITMQ_URL", ""))
        if (
            not infra.get("RABBITMQ_USER")
            or not infra.get("RABBITMQ_PASSWORD")
            or unquote(broker.username or "") != infra["RABBITMQ_USER"]
            or unquote(broker.password or "") != infra["RABBITMQ_PASSWORD"]
        ):
            raise ValueError(
                f"{service}.env RABBITMQ_URL credentials must match infra.env"
            )
    for service in STORAGE_SERVICES:
        for key, expected_key in (
            ("AWS_ACCESS_KEY_ID", "MINIO_ROOT_USER"),
            ("AWS_SECRET_ACCESS_KEY", "MINIO_ROOT_PASSWORD"),
        ):
            if (
                not infra.get(expected_key)
                or configs[service].get(key) != infra[expected_key]
            ):
                raise ValueError(
                    f"{service}.env {key} must match infra.env {expected_key}"
                )
    for name, keys in REQUIRED.items():
        for key in keys:
            value = configs[name].get(key, "")
            if not value or "replace-me" in value:
                raise ValueError(f"{name}.env requires {key}")
    caller = configs["llm-caller"]
    for profile in ("CHUNKER", "SFT"):
        value = caller.get(f"LLM_{profile}_BASE_URL") or caller.get("LLM_BASE_URL", "")
        if not value or "replace-me" in value:
            raise ValueError(
                f"llm-caller.env requires LLM_{profile}_BASE_URL or LLM_BASE_URL"
            )
    if configs["sft-worker"]["USE_MOCK_MODEL"] != "0":
        raise ValueError("sft-worker.env must set USE_MOCK_MODEL=0")
    if configs["ops-api"]["OPS_ENGINE"] != "rabbit":
        raise ValueError("ops-api.env must set OPS_ENGINE=rabbit")
    for key, services in (
        ("OPS_S3_BUCKET", STORAGE_SERVICES),
        ("OPS_SERVICE_TOKEN", TOKEN_SERVICES),
    ):
        values = {configs[name].get(key, "") for name in services}
        if (
            len(values) != 1
            or not next(iter(values))
            or "replace-me" in next(iter(values))
        ):
            raise ValueError(f"{key} must match across service env files")


def pages(client: httpx.Client, path: str) -> list[dict]:
    rows = []
    cursor = None
    while True:
        response = client.get(
            path, params={"limit": 200, **({"cursor": cursor} if cursor else {})}
        )
        response.raise_for_status()
        page = response.json()
        rows.extend(page["items"])
        cursor = page.get("next_cursor")
        if not cursor:
            return rows


def run(client: httpx.Client, pdf: Path, timeout: int, interval: float) -> dict:
    started_at = time.monotonic()
    if pdf.suffix.lower() != ".pdf" or not 0 < pdf.stat().st_size <= 500 * 1024 * 1024:
        raise ValueError("supply a nonempty PDF no larger than 500 MiB")
    with pdf.open("rb") as stream:
        response = client.post(
            "/v1/jobs",
            files={"pdf_file": (pdf.name, stream, "application/pdf")},
            headers={"Idempotency-Key": "llm-e2e-" + uuid.uuid4().hex},
        )
    response.raise_for_status()
    if response.status_code != 202:
        raise AssertionError(f"unexpected submission status: {response.status_code}")
    job_id = response.json()["job_id"]
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        response = client.get(f"/v1/ops/jobs/{job_id}")
        response.raise_for_status()
        job = response.json()
        if job["status"] == "completed":
            break
        if job["status"] in {"failed", "cancelled"}:
            raise AssertionError(f"job {job_id} ended as {job['status']}")
        time.sleep(interval)
    else:
        raise TimeoutError(f"job {job_id} did not complete in {timeout}s")

    stages = client.get(f"/v1/ops/jobs/{job_id}/stages")
    stages.raise_for_status()
    stage_rows = stages.json()["items"]
    observed = {row["name"]: row["status"] for row in stage_rows}
    for name in ("ocr", "chunker", "sft", "review", "publish"):
        if observed.get(name) != "completed":
            raise AssertionError(f"job {job_id}: {name} is {observed.get(name)}")
    chunks = pages(client, f"/v1/ops/jobs/{job_id}/chunks")
    if not chunks or any(row["status"] != "completed" for row in chunks):
        raise AssertionError(f"job {job_id} has incomplete SFT chunks")
    response = client.get(f"/v1/jobs/{job_id}/download/sft_pairs.jsonl")
    response.raise_for_status()
    digest = hashlib.sha256(response.content).hexdigest()
    if digest != response.headers.get("X-Content-SHA256"):
        raise AssertionError(f"job {job_id} download checksum mismatch")
    pairs = [line for line in response.content.splitlines() if line.strip()]
    if not pairs:
        raise AssertionError(f"job {job_id} produced no selected SFT pairs")
    return {
        "job_id": job_id,
        "chunks": len(chunks),
        "pairs": len(pairs),
        "dataset_sha256": digest,
        "elapsed_seconds": round(time.monotonic() - started_at, 3),
        "stage_seconds": {
            row["name"]: round(row["ended"] - row["started"], 3)
            for row in stage_rows
            if isinstance(row.get("started"), (int, float))
            and isinstance(row.get("ended"), (int, float))
        },
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--env-dir", type=Path, default=Path("deploy/env"))
    parser.add_argument("--pdf", type=Path, nargs="+")
    parser.add_argument("--base-url", default="http://127.0.0.1:8080")
    parser.add_argument("--timeout", type=int, default=7200)
    args = parser.parse_args()
    check_config(args.env_dir)
    if args.pdf is None:
        print("service env configuration ready; no network request made")
        return
    if args.timeout <= 0:
        raise ValueError("timeout must be positive")
    with httpx.Client(
        base_url=args.base_url, timeout=60, follow_redirects=True
    ) as client:
        for pdf in args.pdf:
            print(run(client, pdf, args.timeout, interval=5), flush=True)


if __name__ == "__main__":
    main()
