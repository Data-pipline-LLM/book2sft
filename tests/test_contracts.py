import unittest

from packages.contracts import Envelope, LLMRequest, LLMResponse


class EnvelopeCase(unittest.TestCase):
    def test_round_trip_and_reject_unsupported_version(self):
        message = Envelope(
            "event-1",
            "ocr.requested",
            1,
            "job-1",
            "book-1",
            None,
            1,
            0,
            "ocr:job-1:0",
            {"input_ref": "abc"},
        )
        self.assertEqual(Envelope.from_json(message.to_json()), message)
        with self.assertRaises(ValueError):
            Envelope.from_json(
                message.to_json().replace(b'"schema_version":1', b'"schema_version":2')
            )

    def test_llm_rpc_contract(self):
        request = LLMRequest(
            "request-1",
            1,
            "ocr",
            "q.llm.responses.worker-1",
            "/v1/chat/completions",
            {"model": "vision", "messages": []},
        )
        self.assertEqual(LLMRequest.from_json(request.to_json()), request)
        response = LLMResponse("request-1", 1, 200, {"choices": []})
        self.assertEqual(LLMResponse.from_json(response.to_json()), response)
        with self.assertRaises(ValueError):
            LLMRequest("request-1", 1, "ocr", "q.events", "/v1/chat/completions", {})
        with self.assertRaises(ValueError):
            LLMRequest("request-1", 1, "ocr", request.reply_to, "http://other/", {})
