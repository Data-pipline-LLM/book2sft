"""Call the existing Chunker OCR mode without changing its HTTP contract."""

import asyncio
from typing import BinaryIO
import httpx


async def extract(
    client: httpx.AsyncClient,
    base_url: str,
    pdf: bytes | BinaryIO,
    filename: str,
    headers: dict[str, str],
    poll_interval: float = 1.0,
) -> bytes:
    base = base_url.rstrip("/")
    response = await client.post(
        f"{base}/v1/jobs",
        headers={**headers, "X-Chunker-Mode": "ocr-only"},
        files={"pdf_file": (filename, pdf, "application/pdf")},
    )
    response.raise_for_status()
    job_id = response.json().get("job_id")
    if not job_id:
        raise ValueError("OCR submit response has no job_id")
    while True:
        response = await client.get(f"{base}/v1/jobs/{job_id}")
        response.raise_for_status()
        status = str(response.json().get("status") or "queued").lower()
        if status == "completed":
            break
        if status in {"failed", "cancelled"}:
            raise RuntimeError(f"OCR job {status}")
        await asyncio.sleep(poll_interval)
    response = await client.get(f"{base}/v1/jobs/{job_id}/download/ocr.json")
    response.raise_for_status()
    return response.content
