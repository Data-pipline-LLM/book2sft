import unittest

from packages.contracts import Envelope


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
