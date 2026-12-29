"""Regression tests for the isolated synchronous SFT generator execution pool.

Run from Data-construction-pipeline repository root:
    python -m unittest discover -s test -p 'test_sft_step2_generator.py' -v
"""
import asyncio
import importlib.util
import os
import sys
import threading
import types
import unittest
from enum import Enum
from pathlib import Path
from unittest.mock import patch

import httpx

ROOT = Path(__file__).resolve().parents[1]
VENDOR = ROOT / "services/sft-worker/src/sft_worker/vendor"


class _AnyObject:
    def __init__(self, **kwargs):
        self.__dict__.update(kwargs)


class _Decision(Enum):
    REJECT = "reject"


class _ASGIPassthrough:
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        await self.app(scope, receive, send)


class _BlockingGenerator:
    gate = threading.Event()

    def __init__(self, **kwargs):
        self.last_progress = {"stage": "done"}
        self.last_timings = {"total_sec": 0}
        self.last_metrics = {}
        self.last_diagnostics = []
        self.generation_language = "fa"

    def generate(self, *_args, **_kwargs):
        if not self.gate.wait(timeout=10):
            raise RuntimeError("mock generator never released")
        return []


def _stub_modules():
    api_client = types.ModuleType("api_client")
    api_client.Gemma4APIClient = _AnyObject
    generator = types.ModuleType("generate_instruction")
    generator.InstructionGenerator = _BlockingGenerator
    diversity = types.ModuleType("diversity_engine")
    diversity.AttributeInjector = _AnyObject
    models = types.ModuleType("models")
    models.AssessmentResult = _AnyObject
    models.Decision = _Decision
    models.DocumentChunk = _AnyObject
    models.Layer2Scores = _AnyObject
    services = types.ModuleType("services")
    services.__path__ = []
    telemetry = types.ModuleType("services.ops_telemetry")
    telemetry.configure = lambda *_args, **_kwargs: None
    telemetry.traced_model = lambda inner: inner
    telemetry.TelemetryMiddleware = _ASGIPassthrough
    control = types.ModuleType("services.ops_control")
    control.ServiceTokenMiddleware = _ASGIPassthrough
    return {
        "api_client": api_client,
        "generate_instruction": generator,
        "diversity_engine": diversity,
        "models": models,
        "services": services,
        "services.ops_telemetry": telemetry,
        "services.ops_control": control,
    }


def _load_generator_app():
    path = VENDOR / "services/generate_instruction/app.py"
    spec = importlib.util.spec_from_file_location("_sft_step2_test_app", path)
    module = importlib.util.module_from_spec(spec)
    with patch.dict(sys.modules, _stub_modules()), patch.dict(
        os.environ,
        {"SFT_GENERATOR_WORKERS": "1", "SFT_GENERATOR_MAX_QUEUE": "1", "USE_MOCK_MODEL": "1"},
    ):
        spec.loader.exec_module(module)
    return module


class GeneratorRuntimeTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        _BlockingGenerator.gate.clear()
        self.mod = _load_generator_app()
        self.client = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=self.mod.app), base_url="http://unit-test"
        )

    async def asyncTearDown(self):
        _BlockingGenerator.gate.set()
        await self.client.aclose()
        self.mod._GENERATOR_POOL.shutdown(wait=True)

    async def _wait_for(self, *, active, queued):
        for _ in range(150):
            counters = self.mod._generation_metrics()["generator"]
            if counters["active"] == active and counters["queued"] == queued:
                return
            await asyncio.sleep(0.02)
        self.fail(f"Generation counters did not become active={active} queued={queued}")

    async def test_health_and_metrics_remain_responsive_when_pool_saturated(self):
        req = {"chunk": {"content": "sample"}, "assessment": {}}
        first = asyncio.create_task(self.client.post("/generate", json=req))
        await self._wait_for(active=1, queued=0)
        second = asyncio.create_task(self.client.post("/generate", json=req))
        await self._wait_for(active=1, queued=1)

        health = await asyncio.wait_for(self.client.get("/health"), timeout=1)
        self.assertEqual(health.status_code, 200)
        self.assertEqual(health.json()["generation_runtime"]["generator"]["queued"], 1)
        metrics = await asyncio.wait_for(
            self.client.get("/internal/generation-metrics"), timeout=1
        )
        self.assertEqual(metrics.status_code, 200)
        self.assertEqual(metrics.json()["generator"]["active"], 1)

        rejected = await self.client.post("/generate", json=req)
        self.assertEqual(rejected.status_code, 503)
        self.assertEqual(self.mod._generation_metrics()["generator"]["total_rejected"], 1)

        _BlockingGenerator.gate.set()
        results = await asyncio.wait_for(asyncio.gather(first, second), timeout=5)
        self.assertEqual([r.status_code for r in results], [200, 200])
        self.assertEqual(results[0].json()["count"], 0)
        counters = self.mod._generation_metrics()["generator"]
        self.assertEqual(counters["active"], 0)
        self.assertEqual(counters["queued"], 0)
        self.assertEqual(counters["total_completed"], 2)


class LLMLimiterMetricsTest(unittest.TestCase):
    def test_waiting_and_active_counts_are_balanced(self):
        mod = _load_generator_app()
        mod._GLOBAL_LLM_SEMAPHORE = threading.BoundedSemaphore(1)
        model_entered = threading.Event()
        release = threading.Event()

        class SlowModel:
            def generate(self):
                model_entered.set()
                if not release.wait(timeout=5):
                    raise RuntimeError("mock model timeout")
                return "ok"

        limited = mod.ConcurrencyLimitedModel(SlowModel())
        result = []
        t1 = threading.Thread(target=lambda: result.append(limited.generate()))
        t2 = threading.Thread(target=lambda: result.append(limited.generate()))
        try:
            t1.start()
            self.assertTrue(model_entered.wait(timeout=2))
            t2.start()
            import time
            until = time.monotonic() + 2
            while time.monotonic() < until:
                counters = mod._generation_metrics()["llm_calls"]
                if counters["active"] == 1 and counters["waiting"] == 1:
                    break
                time.sleep(0.01)
            self.assertEqual(counters["active"], 1)
            self.assertEqual(counters["waiting"], 1)
        finally:
            release.set()
            t1.join(timeout=3)
            t2.join(timeout=3)
            mod._GENERATOR_POOL.shutdown(wait=True)
        self.assertEqual(result, ["ok", "ok"])
        counters = mod._generation_metrics()["llm_calls"]
        self.assertEqual(counters["active"], 0)
        self.assertEqual(counters["waiting"], 0)
        self.assertEqual(counters["total_completed"], 2)


class LLMClientDiagnosticsTest(unittest.TestCase):
    def test_timeout_classification_and_safe_http_status(self):
        path = VENDOR / "api_client.py"
        spec = importlib.util.spec_from_file_location("_sft_step2_api_client", path)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        self.assertEqual(mod._safe_transient_reason(asyncio.TimeoutError()), "TimeoutError")
        self.assertEqual(
            mod._safe_transient_reason(mod._TransientLLMError("HTTP 503: sensitive text")),
            "HTTP 503",
        )


if __name__ == "__main__":
    unittest.main()
