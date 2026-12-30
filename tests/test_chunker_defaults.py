"""Regression tests for the tuned Chunker output-token ceiling."""

import importlib
import sys
from pathlib import Path
from types import SimpleNamespace


REPO = Path(__file__).resolve().parents[1]


def chunker_modules():
    src = str(REPO / "services/chunker-worker/src")
    if src not in sys.path:
        sys.path.insert(0, src)
    local = importlib.import_module("chunker_worker.local")
    source = importlib.import_module("chunker_worker.source_v14")
    return local, source


def test_local_chunker_defaults_to_1536_output_tokens(monkeypatch):
    local, _ = chunker_modules()
    monkeypatch.setenv("CHUNKER_LLM_URL", "http://llm/v1/chat/completions")
    monkeypatch.delenv("CHUNKER_LLM_MAX_OUTPUT_TOKENS", raising=False)

    def fake_run(command, **kwargs):
        assert command[command.index("--llm-max-output-tokens") + 1] == "1536"
        output = Path(command[command.index("--output-root") + 1]) / "book"
        output.mkdir(parents=True)
        (output / "chunks.jsonl").write_bytes(b'{"id":"one"}\n')
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(local.subprocess, "run", fake_run)
    assert local.chunk(b'{"pages": []}') == b'{"id":"one"}\n'


def test_vendored_chunker_defaults_match_local_worker(monkeypatch):
    _, source = chunker_modules()
    assert source.LLMConfig(url="http://llm/v1", model="test").max_output_tokens == 1536
    monkeypatch.setattr(
        sys,
        "argv",
        ["source_v14.py", "--output-root", "/tmp/out", "--llm-url", "http://llm/v1"],
    )
    args = source.parse_args()
    assert args.llm_max_output_tokens == 1536


def test_local_chunker_accepts_explicit_output_token_override(monkeypatch):
    local, _ = chunker_modules()
    monkeypatch.setenv("CHUNKER_LLM_URL", "http://llm/v1/chat/completions")
    monkeypatch.setenv("CHUNKER_LLM_MAX_OUTPUT_TOKENS", "2048")

    def fake_run(command, **kwargs):
        assert command[command.index("--llm-max-output-tokens") + 1] == "2048"
        output = Path(command[command.index("--output-root") + 1]) / "book"
        output.mkdir(parents=True)
        (output / "chunks.jsonl").write_bytes(b'{"id":"one"}\n')
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(local.subprocess, "run", fake_run)
    assert local.chunk(b'{"pages": []}') == b'{"id":"one"}\n'
