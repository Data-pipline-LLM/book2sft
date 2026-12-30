"""Disposable OCR-only HTTP fixture for local queue integration tests."""

import json
import os
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer


class Handler(BaseHTTPRequestHandler):
    def do_POST(self):
        length = int(self.headers.get("Content-Length", "0"))
        body = self.rfile.read(length)
        ocr = self.headers.get("X-Chunker-Mode") == "ocr-only"
        if (
            self.path != "/v1/jobs"
            or (b'name="pdf_file"' if ocr else b'name="ocr_file"') not in body
        ):
            self.send_error(400)
            return
        self.reply(202, {"job_id": "probe-ocr" if ocr else "probe-chunker"})

    def do_GET(self):
        if self.path in {"/v1/jobs/probe-ocr", "/v1/jobs/probe-chunker"}:
            self.reply(200, {"status": "completed"})
        elif self.path == "/v1/jobs/probe-ocr/download/ocr.json":
            self.reply(200, {"pages": [{"cells": [{"text": "probe"}]}]})
        elif self.path == "/v1/jobs/probe-chunker/download/chunks.jsonl":
            data = b'{"id":"probe-chunk-1","text":"probe"}\n'
            if os.getenv("FAKE_CHUNKER_TWO") == "1":
                data += b'{"id":"probe-chunk-2","text":"probe two"}\n'
            self.reply_bytes(200, data)
        else:
            self.send_error(404)

    def reply(self, status, value):
        self.reply_bytes(status, json.dumps(value).encode())

    def reply_bytes(self, status, data):
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


if __name__ == "__main__":
    ThreadingHTTPServer(("0.0.0.0", 8080), Handler).serve_forever()
