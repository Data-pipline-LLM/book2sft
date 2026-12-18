"""Disposable SFT /run fixture for local queue integration tests."""

import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer


class Handler(BaseHTTPRequestHandler):
    def do_POST(self):
        length = int(self.headers.get("Content-Length", "0"))
        try:
            request = json.loads(self.rfile.read(length))
        except ValueError:
            self.send_error(400)
            return
        if (
            self.path != "/run"
            or request.get("mode") != "instruction"
            or not request.get("chunk_id")
        ):
            self.send_error(400)
            return
        data = json.dumps(
            {"pairs": [{"instruction": "probe", "output": "ok"}]}
        ).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


if __name__ == "__main__":
    ThreadingHTTPServer(("0.0.0.0", 8080), Handler).serve_forever()
