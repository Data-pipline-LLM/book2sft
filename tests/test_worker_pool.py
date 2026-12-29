import importlib
import sys
from pathlib import Path

import pytest


class FakeChild:
    def __init__(self, returncode=None):
        self.returncode = returncode
        self.terminate_calls = 0
        self.kill_calls = 0
        self.wait_calls = 0

    def poll(self):
        return self.returncode

    def terminate(self):
        self.terminate_calls += 1
        if self.returncode is None:
            self.returncode = -15

    def kill(self):
        self.kill_calls += 1
        self.returncode = -9

    def wait(self, timeout=None):
        self.wait_calls += 1
        return self.returncode


def load_pool(service, package):
    sys.path.insert(
        0, str(Path(__file__).resolve().parents[1] / "services" / service / "src")
    )
    return importlib.import_module(package + ".pool")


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
    pool = load_pool(service, package)
    monkeypatch.setenv(prefix + "_PROCESSES", str(count))
    monkeypatch.setenv(prefix + "_OUTBOX_DB", "/data/outbox.sqlite")
    handlers = []
    monkeypatch.setattr(pool.signal, "signal", lambda _, handler: handlers.append(handler))
    launched = []
    children = []

    def fake_popen(args, env):
        child = FakeChild()
        launched.append((args, env))
        children.append(child)
        return child

    def fake_sleep(_):
        handlers[-1]()

    monkeypatch.setattr(pool.subprocess, "Popen", fake_popen)
    monkeypatch.setattr(pool.time, "monotonic", lambda: 0.0)
    monkeypatch.setattr(pool.time, "sleep", fake_sleep)

    pool.main()
    assert len(launched) == count
    assert [env[prefix + "_OUTBOX_DB"] for _, env in launched] == [
        "/data/outbox.sqlite",
        *[f"/data/outbox-{i}.sqlite" for i in range(1, count)],
    ]
    if service != "ocr-worker":
        assert len({env["LLM_RPC_ID_FILE"] for _, env in launched}) == count
        assert [env["LLM_RPC_PORT"] for _, env in launched] == [
            str(8765 + i) for i in range(count)
        ]
    assert all(child.terminate_calls == 1 for child in children)
    assert all(child.kill_calls == 0 for child in children)


@pytest.mark.parametrize(
    "service,package,prefix",
    [
        ("ocr-worker", "ocr_worker", "OCR"),
        ("chunker-worker", "chunker_worker", "CHUNKER"),
        ("sft-worker", "sft_worker", "SFT"),
    ],
)
def test_exited_child_restarts_without_stopping_siblings(
    monkeypatch, service, package, prefix
):
    pool = load_pool(service, package)
    monkeypatch.setenv(prefix + "_PROCESSES", "3")
    monkeypatch.setenv(prefix + "_OUTBOX_DB", "/data/outbox.sqlite")
    handlers = []
    monkeypatch.setattr(pool.signal, "signal", lambda _, handler: handlers.append(handler))
    clock = [0.0]
    ticks = [0]
    launched = []
    children = []

    def fake_popen(args, env):
        index = len(launched)
        child = FakeChild(returncode=1 if index == 0 else None)
        launched.append((args, env))
        children.append(child)
        return child

    def fake_sleep(_):
        clock[0] += pool.POLL_INTERVAL_SECONDS
        ticks[0] += 1
        if ticks[0] == 2:
            handlers[-1]()

    monkeypatch.setattr(pool.subprocess, "Popen", fake_popen)
    monkeypatch.setattr(pool.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(pool.time, "sleep", fake_sleep)

    pool.main()
    assert len(launched) == 4
    assert launched[3][1][prefix + "_OUTBOX_DB"] == launched[0][1][prefix + "_OUTBOX_DB"]
    if service != "ocr-worker":
        assert launched[3][1]["LLM_RPC_ID_FILE"] == launched[0][1]["LLM_RPC_ID_FILE"]
        assert launched[3][1]["LLM_RPC_PORT"] == launched[0][1]["LLM_RPC_PORT"]
    assert children[0].terminate_calls == 0
    assert children[1].terminate_calls == 1
    assert children[2].terminate_calls == 1
    assert children[3].terminate_calls == 1
