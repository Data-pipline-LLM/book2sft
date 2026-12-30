import asyncio
import hashlib
import json
import sys
from pathlib import Path

import fitz
import httpx
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from ocr_worker.worker import execute
from ocr_worker import local
from packages.contracts import Envelope


def test_external_ocr_preserves_chunker_input_shape(monkeypatch):
    pdf = fitz.open()
    pdf.new_page()
    content = pdf.tobytes()
    digest = hashlib.sha256(content).hexdigest()
    seen = []
    options = []

    def respond(request):
        seen.append(request)
        return httpx.Response(200, json={"pages": [{"page_no": 0, "cells": [
            {"category": "Text", "text": "متن کتاب", "bbox": [1, 2, 3, 4]}
        ]}]})

    client = httpx.Client

    def fake_client(**kwargs):
        options.append(kwargs)
        return client(
            transport=httpx.MockTransport(respond),
            **{k: v for k, v in kwargs.items() if k != "proxy"},
        )
    monkeypatch.setattr(local.httpx, "Client", fake_client)
    monkeypatch.setenv("OCR_ADDRESS", "https://ocr.example.test")
    monkeypatch.setenv("OCR_API_KEY", "test-secret")
    monkeypatch.delenv("OCR_PROXY_URL", raising=False)

    class Body:
        def iter_chunks(self, chunk_size):
            yield content

        def close(self):
            pass

    class Objects:
        def get_object(self, **kwargs):
            return {"Body": Body()}

        def put_object(self, **kwargs):
            self.saved = kwargs

    objects = Objects()
    event = Envelope(
        "event", "ocr.requested", 1, "job", "book", None, 1, 1,
        "ocr:job:1", {"input_object": {"key": "a" * 32 + "/" + digest, "sha256": digest}},
    )
    artifact = asyncio.run(execute(event, objects, "bucket"))
    parsed = json.loads(objects.saved["Body"])
    assert parsed["pages"][0]["page_no"] == 0
    assert parsed["pages"][0]["blocks"][0]["text"] == "متن کتاب"
    assert parsed["pages"][0]["blocks"][0]["bbox"] == [1, 2, 3, 4]
    assert artifact["sha256"] == hashlib.sha256(objects.saved["Body"]).hexdigest()
    assert seen[0].url.path == "/ocr/pdf"
    assert seen[0].headers["authorization"] == "Bearer test-secret"
    assert b'name="pdf_file"' in seen[0].content
    assert b'name="quality_retry"' in seen[0].content
    assert options[0]["proxy"] is None and options[0]["trust_env"] is False


def test_external_ocr_error_does_not_fall_back(monkeypatch):
    client = httpx.Client
    options = []

    def fake_client(**kwargs):
        options.append(kwargs)
        return client(
            transport=httpx.MockTransport(
                lambda _: httpx.Response(401, json={"detail": "invalid key"})
            ),
            **{k: v for k, v in kwargs.items() if k != "proxy"},
        )
    monkeypatch.setattr(local.httpx, "Client", fake_client)
    monkeypatch.setenv("OCR_ADDRESS", "https://ocr.example.test")
    monkeypatch.setenv("OCR_API_KEY", "bad-key")
    monkeypatch.setenv("OCR_PROXY_URL", "socks5://host.docker.internal:1081")
    with pytest.raises(httpx.HTTPStatusError) as error:
        local.extract(b"%PDF-test")
    assert error.value.response.status_code == 401
    assert options[0]["proxy"] == "socks5://host.docker.internal:1081"


def test_ocr_normalization_preserves_page_numbers_blocks_and_table_text(monkeypatch):
    def respond(request):
        return httpx.Response(200, json={"pages": [
            {"cells": [
                {"category": "Table", "text": "<table><tr><td>x</td></tr></table>", "plain_text": "x 1"},
                {"text": "بدون دسته"},
            ]},
            {"page_no": 7, "blocks": [
                {"category": "Text", "text": "  "},
                {"category": "Text", "text": "متن صفحه هفت"},
            ]},
        ]})

    client = httpx.Client

    def fake_client(**kwargs):
        return client(
            transport=httpx.MockTransport(respond),
            **{k: v for k, v in kwargs.items() if k != "proxy"},
        )
    monkeypatch.setattr(local.httpx, "Client", fake_client)
    monkeypatch.setenv("OCR_ADDRESS", "https://ocr.example.test")
    monkeypatch.setenv("OCR_API_KEY", "test-secret")
    monkeypatch.delenv("OCR_PROXY_URL", raising=False)

    parsed = json.loads(local.extract(b"%PDF-test"))
    assert [page["page_no"] for page in parsed["pages"]] == [0, 7]
    first = parsed["pages"][0]["blocks"]
    assert first[0]["category"] == "Table"
    assert first[0]["text"] == "x 1"
    assert first[1]["category"] == "Text"
    assert first[1]["text"] == "بدون دسته"
    second = parsed["pages"][1]["blocks"]
    assert [block["text"] for block in second] == ["  ", "متن صفحه هفت"]
