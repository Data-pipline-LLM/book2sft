"""Regression tests for OCR HTTP client proxy configuration."""

import importlib
import json
import sys
from pathlib import Path

import httpx


REPO = Path(__file__).resolve().parents[1]


def load_local():
    src = str(REPO / "services/ocr-worker/src")
    if src not in sys.path:
        sys.path.insert(0, src)
    return importlib.import_module("ocr_worker.local")


def test_ocr_client_disables_implicit_environment_proxies(monkeypatch):
    local = load_local()
    options = []
    real_client = httpx.Client

    def respond(request):
        return httpx.Response(200, json={"pages": [{"cells": [{"text": "x"}]}]})

    def fake_client(**kwargs):
        options.append(kwargs)
        return real_client(
            transport=httpx.MockTransport(respond),
            **{key: value for key, value in kwargs.items() if key not in {"proxy", "trust_env"}},
        )

    monkeypatch.setattr(local.httpx, "Client", fake_client)
    monkeypatch.setenv("OCR_ADDRESS", "https://ocr.example.test")
    monkeypatch.setenv("OCR_API_KEY", "test-secret")
    monkeypatch.delenv("OCR_PROXY_URL", raising=False)

    parsed = json.loads(local.extract(b"%PDF-test"))

    assert parsed["pages"][0]["blocks"][0]["text"] == "x"
    assert options[0]["trust_env"] is False
    assert options[0]["proxy"] is None


def test_ocr_client_uses_explicit_proxy_without_implicit_proxy_fallback(monkeypatch):
    local = load_local()
    options = []
    real_client = httpx.Client

    def respond(request):
        return httpx.Response(200, json={"pages": [{"cells": [{"text": "x"}]}]})

    def fake_client(**kwargs):
        options.append(kwargs)
        return real_client(
            transport=httpx.MockTransport(respond),
            **{key: value for key, value in kwargs.items() if key not in {"proxy", "trust_env"}},
        )

    monkeypatch.setattr(local.httpx, "Client", fake_client)
    monkeypatch.setenv("OCR_ADDRESS", "https://ocr.example.test")
    monkeypatch.setenv("OCR_API_KEY", "test-secret")
    monkeypatch.setenv("OCR_PROXY_URL", "socks5://host.docker.internal:1081")

    local.extract(b"%PDF-test")

    assert options[0]["trust_env"] is False
    assert options[0]["proxy"] == "socks5://host.docker.internal:1081"
