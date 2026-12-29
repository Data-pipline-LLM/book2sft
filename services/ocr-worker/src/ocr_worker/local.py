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
        if not isinstance(page, dict):
            continue
        cells = page.get("cells")
        if not isinstance(cells, list):
            cells = page.get("blocks")
        if not isinstance(cells, list):
            cells = []

        blocks = []
        for cell in cells:
            if not isinstance(cell, dict):
                continue
            category = str(cell.get("category") or "Text")
            text = str(cell.get("text") or "")
            if category.lower() == "table" and str(cell.get("plain_text") or "").strip():
                text = str(cell.get("plain_text"))
            block = dict(cell)
            block["category"] = category
            block["text"] = text
            blocks.append(block)

        pages.append({"page_no": page.get("page_no", index), "blocks": blocks})

    if not pages:
        raise ValueError("OCR API returned no usable pages")
    if not any(
        str(block.get("text") or "").strip()
        for page in pages
        for block in page["blocks"]
    ):
        raise ValueError("OCR API found no text in PDF")
    return json.dumps({"pages": pages}, ensure_ascii=False).encode()
