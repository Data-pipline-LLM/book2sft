"""Call the existing Chunker API with a saved OCR export."""

import asyncio
import httpx


async def chunk(
    client: httpx.AsyncClient,
    base_url: str,
    ocr_json: bytes,
    headers: dict[str, str],
    poll_interval: float = 1.0,
) -> bytes:
    base = base_url.rstrip("/")
    response = await client.post(
        f"{base}/v1/jobs",
        headers=headers,
        files={"ocr_file": ("ocr.json", ocr_json, "application/json")},
    )
    response.raise_for_status()
    job_id = response.json().get("job_id")
    if not job_id:
        raise ValueError("Chunker submit response has no job_id")
    while True:
        response = await client.get(f"{base}/v1/jobs/{job_id}")
        response.raise_for_status()
        status = str(response.json().get("status") or "queued").lower()
        if status == "completed":
            break
        if status in {"failed", "cancelled"}:
            raise RuntimeError(f"Chunker job {status}")
        await asyncio.sleep(poll_interval)
    response = await client.get(f"{base}/v1/jobs/{job_id}/download/chunks.jsonl")
    response.raise_for_status()
    return response.content
