import importlib
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest


@pytest.mark.parametrize(
    "service,package,prefix,count",
    [
        ("ocr-worker", "ocr_worker", "OCR", 2),
        ("chunker-worker", "chunker_worker", "CHUNKER", 2),
        ("sft-worker", "sft_worker", "SFT", 6),
        ("sft-worker", "sft_worker", "SFT", 100),
    ],
)
def test_processes_have_separate_durable_state(
    monkeypatch, service, package, prefix, count
):
    sys.path.insert(
        0, str(Path(__file__).resolve().parents[1] / "services" / service / "src")
    )
    pool = importlib.import_module(package + ".pool")
    monkeypatch.setenv(prefix + "_PROCESSES", str(count))
    monkeypatch.setenv(prefix + "_OUTBOX_DB", "/data/outbox.sqlite")
    monkeypatch.setattr(pool.signal, "signal", lambda *_: None)
    launched = []

    def fake_popen(args, env):
        launched.append((args, env))
        return SimpleNamespace(poll=lambda: 0, wait=lambda **_: 0)

    monkeypatch.setattr(pool.subprocess, "Popen", fake_popen)
    with pytest.raises(SystemExit):
        pool.main()
    assert len(launched) == count
    assert [env[prefix + "_OUTBOX_DB"] for _, env in launched] == [
        "/data/outbox.sqlite",
        *[f"/data/outbox-{i}.sqlite" for i in range(1, count)],
    ]
    if service != "ocr-worker":
        assert len({env["LLM_RPC_ID_FILE"] for _, env in launched}) == count
        assert [env["LLM_RPC_PORT"] for _, env in launched] == [str(8765 + i) for i in range(count)]
