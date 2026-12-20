import unittest
from unittest.mock import patch

import httpx
from backend.ops import llm_gateway as gateway
from backend.ops.child_retry import child_submission_state


class ChildRetryTests(unittest.TestCase):
    def test_manual_retry_creates_new_child_and_inherits_cache(self):
        snapshot = {"job": {"downstream_job_id": "old"}}
        self.assertEqual(child_submission_state("chunker", {"status": "pending"}, snapshot), (None, "old"))
        self.assertEqual(child_submission_state("ocr", {"status": "pending"}, snapshot), (None, None))
        self.assertEqual(child_submission_state("chunker", {"status": "running"}, snapshot), ("old", None))


class CircuitTests(unittest.TestCase):
    def test_open_late_response_half_open_and_recover(self):
        now = [100.0]
        breaker = gateway.UpstreamCircuit(threshold=2, cooldown=10, clock=lambda: now[0])
        first = breaker.permit()
        second = breaker.permit()
        breaker.record(first, True)
        breaker.record(second, True)
        breaker.record(first, False)  # late success cannot close a new epoch
        self.assertEqual(breaker.snapshot()["state"], "open")
        with self.assertRaises(gateway.CircuitOpen):
            breaker.permit()
        now[0] += 11
        probe = breaker.permit()
        with self.assertRaises(gateway.CircuitOpen):
            breaker.permit()
        breaker.record(probe, False)
        self.assertEqual(breaker.snapshot()["state"], "closed")


class GatewayTests(unittest.IsolatedAsyncioTestCase):
    async def test_circuit_open_does_not_forward_or_leak_slots(self):
        calls = []
        async def handler(request):
            calls.append(request)
            raise httpx.ConnectError("unavailable", request=request)
        upstream = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        scheduler = gateway.FairAdmissionScheduler(2, 4)
        await scheduler.start()
        self.addAsyncCleanup(scheduler.close)
        self.addAsyncCleanup(upstream.aclose)
        gateway.app.state.upstream = upstream
        gateway.app.state.scheduler = scheduler
        gateway.app.state.circuit = gateway.UpstreamCircuit(threshold=1, cooldown=30)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=gateway.app), base_url="http://test") as client:
            with patch.object(gateway, "UPSTREAM_ATTEMPTS", 1):
                first = await client.post("/v1/chat/completions", json={})
                second = await client.post("/v1/chat/completions", json={})
            self.assertEqual(first.status_code, 502)
            self.assertEqual(second.status_code, 503)
            self.assertEqual(second.json()["error"]["type"], "llm_gateway_circuit_open")
            self.assertIn("Retry-After", second.headers)
            self.assertEqual(len(calls), 1)
            self.assertEqual(scheduler.snapshot()["active"], 0)


if __name__ == "__main__":
    unittest.main()
