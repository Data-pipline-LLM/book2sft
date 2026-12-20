"""Extract the OCR JSON shape consumed by the supplied Persian chunker."""

import base64
import json
import os

import fitz
import httpx


def vision_ocr(image: bytes) -> str:
    url = os.environ["OCR_LLM_URL"]
    model = os.environ["OCR_LLM_MODEL"]
    if not url or not model:
        raise ValueError("OCR_LLM_URL and OCR_LLM_MODEL are required for scanned PDFs")
    headers = {}
    if key := os.getenv("OCR_LLM_API_KEY"):
        headers["Authorization"] = f"Bearer {key}"
    response = httpx.post(
        url,
        headers=headers,
        json={
            "model": model,
            "temperature": 0,
            "messages": [
                {
                    "role": "user",
                    "content": [
                        {
                            "type": "text",
                            "text": "Transcribe every visible word on this page exactly, preserving Persian text and reading order. Return only the transcription. Do not summarize or add text.",
                        },
                        {
                            "type": "image_url",
                            "image_url": {
                                "url": "data:image/png;base64,"
                                + base64.b64encode(image).decode()
                            },
                        },
                    ],
                }
            ],
        },
        timeout=7200,
    )
    response.raise_for_status()
    content = response.json()["choices"][0]["message"]["content"]
    if not isinstance(content, str) or not content.strip():
        raise ValueError("OCR LLM returned no page text")
    return content.strip()


def extract(pdf: bytes) -> bytes:
    pages = []
    with fitz.open(stream=pdf, filetype="pdf") as document:
        if not document.page_count:
            raise ValueError("PDF has no pages")
        for index, page in enumerate(document):
            blocks = [
                {"category": "Text", "text": block[4].strip()}
                for block in page.get_text("blocks")
                if block[6] == 0 and block[4].strip()
            ]
            if not blocks:
                image = page.get_pixmap(matrix=fitz.Matrix(2, 2)).tobytes("png")
                blocks = [{"category": "Text", "text": vision_ocr(image)}]
            pages.append({"page_no": index + 1, "blocks": blocks})
    if not any(page["blocks"] for page in pages):
        raise ValueError("OCR found no text in PDF")
    return json.dumps({"pages": pages}, ensure_ascii=False).encode()
