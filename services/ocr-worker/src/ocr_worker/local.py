"""External OCR API adapter that emits the chunker's internal page shape."""

import json
import os

import httpx


def extract(pdf: bytes) -> bytes:
    address = os.environ["OCR_ADDRESS"].strip()
    key = os.environ["OCR_API_KEY"].strip()
    if not address or not key:
        raise ValueError("OCR_ADDRESS and OCR_API_KEY are required")
    base = address if "://" in address else "http://" + address
    with httpx.Client(
        proxy=os.getenv("OCR_PROXY_URL") or None,
        timeout=httpx.Timeout(7200, connect=30),
        trust_env=False,
    ) as client:
        response = client.post(
            base.rstrip("/") + "/ocr/pdf",
            headers={"Authorization": "Bearer " + key},
            files={"pdf_file": ("book.pdf", pdf, "application/pdf")},
            data={
                "prompt_mode": os.getenv("OCR_PROMPT_MODE", "prompt_layout_all_en"),
                "post_correct": "false",
                "quality_retry": "true",
                "quality_max_retries": "1",
            },
        )
    response.raise_for_status()
    result = response.json()
    if not isinstance(result, dict) or not isinstance(result.get("pages"), list):
        raise ValueError("OCR API returned no pages")
    pages = []
    for index, page in enumerate(result["pages"]):
        if not isinstance(page, dict) or not isinstance(page.get("cells"), list):
            raise ValueError("OCR API returned an invalid page")
        blocks = [
            cell
            for cell in page["cells"]
            if isinstance(cell, dict)
            and isinstance(cell.get("text"), str)
            and cell["text"].strip()
        ]
        pages.append({"page_no": index + 1, "blocks": blocks})
    if not any(page["blocks"] for page in pages):
        raise ValueError("OCR API found no text in PDF")
    return json.dumps({"pages": pages}, ensure_ascii=False).encode()
