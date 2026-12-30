"""Exercise the standalone scripts against the actual API response shapes, without an LLM."""

import hashlib
import csv
import importlib.util
import json
import os
import subprocess
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PDF = ROOT / "tests/fixtures/sample.pdf"
BODY = b'{"input":"sample","output":"answer"}\n'

SPEC = importlib.util.spec_from_file_location("book_runner", ROOT / "tests/scripts/book_runner.py")
RUNNER = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(RUNNER)


class API(BaseHTTPRequestHandler):
    flaky_requests = 0

    def log_message(self, *_):
        pass

    def send(self, code, payload, headers=None):
        body = payload if isinstance(payload, bytes) else json.dumps(payload).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        for key, value in (headers or {}).items():
            self.send_header(key, value)
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self):
        if self.path != "/v1/jobs":
            return self.send(404, {})
        body = self.rfile.read(int(self.headers["Content-Length"]))
        jid = "sample-failed" if b'filename="failed.pdf"' in body else (
            "sample-flaky" if b'filename="flaky.pdf"' in body else "sample-job"
        )
        self.send(202, {"job_id": jid})

    def do_GET(self):
        if self.path == "/health":
            return self.send(200, {"status": "ok"})
        if self.path == "/v1/ops/jobs/sample-flaky":
            API.flaky_requests += 1
            if API.flaky_requests == 1:
                return self.send(503, {})
            return self.send(200, {"status": "failed", "chunks": {"failed": 1}})
        if self.path == "/v1/ops/jobs/sample-flaky/stages":
            return self.send(200, {"items": []})
        if self.path == "/v1/ops/jobs/sample-job":
            return self.send(200, {"status": "completed", "stages": [
                {"name": name, "status": "completed"}
                for name in ("ocr", "chunker", "sft", "review", "publish")],
                "chunks": {"completed": 1}})
        if self.path == "/v1/ops/jobs/sample-failed":
            return self.send(200, {"status": "failed", "chunks": {"failed": 1}})
        if self.path == "/v1/ops/jobs/sample-failed/stages":
            return self.send(200, {"items": [{"name": "ocr", "status": "completed"}]})
        if self.path == "/v1/ops/jobs/sample-job/stages":
            return self.send(200, {"items": [{"name": name, "started": 1, "ended": 2, "status": "completed"}
                                               for name in ("ocr", "chunker", "sft", "review", "publish")]})
        if self.path.startswith("/v1/ops/jobs/sample-job/chunks?"):
            return self.send(200, {"items": [{"status": "completed"}], "next_cursor": None})
        if self.path == "/v1/jobs/sample-job/download/sft_pairs.jsonl":
            return self.send(200, BODY, {"X-Content-SHA256": hashlib.sha256(BODY).hexdigest()})
        self.send(404, {})


class StandaloneScriptsTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), API)
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()
        cls.api = f"http://127.0.0.1:{cls.server.server_port}"
        cls.rabbit_api = f"http://localhost:{cls.server.server_port}"

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        cls.thread.join()

    def call(self, name, *args):
        return subprocess.run([str(ROOT / "tests/scripts" / name), *map(str, args)],
                              cwd=ROOT, capture_output=True, text=True, timeout=30,
                              env={**os.environ, "BOOK2SFT_TEST_PROXY_RELAY": "0"})

    def test_single_batch_and_shadow(self):
        with tempfile.TemporaryDirectory() as tmp:
            result = Path(tmp) / "results"
            books = Path(tmp) / "books"
            books.mkdir()
            (books / "book1.pdf").write_bytes(PDF.read_bytes())
            single = self.call("run_single_book.sh", "--pdf", PDF, "--api", self.api,
                               "--results-dir", result)
            self.assertEqual(single.returncode, 0, single.stderr + single.stdout)
            self.assertIn("completed", single.stderr)
            row = json.loads((result / "single_book_results.json").read_text())
            self.assertEqual((row["status"], row["chunks"], row["sft_pairs"]), ("completed", 1, 1))
            self.assertEqual(row["checksum"], hashlib.sha256(BODY).hexdigest())
            batch = self.call("run_batch_test.sh", "--books-dir", books, "--api", self.api,
                              "--results-dir", result)
            self.assertEqual(batch.returncode, 0, batch.stderr + batch.stdout)
            self.assertIn("passed=1", batch.stdout)
            if RUNNER.tqdm:
                self.assertIn("Books", batch.stderr)
            shadow = self.call("run_shadow_compare.sh", "--pdf1", PDF, "--pdf2", PDF,
                               "--pdf3", PDF, "--temporal-api", self.api,
                               "--rabbit-api", self.rabbit_api, "--results-dir", result)
            self.assertEqual(shadow.returncode, 0, shadow.stderr + shadow.stdout)
            if RUNNER.tqdm:
                self.assertIn("Shadow pairs", shadow.stderr)
            self.assertEqual(json.loads((result / "shadow_compare.json").read_text())["status"], "pass")
            (books / "book2.pdf").write_bytes(PDF.read_bytes())
            folder_shadow = self.call("run_shadow_compare.sh", "--books-dir", books,
                                      "--temporal-api", self.api, "--rabbit-api", self.rabbit_api,
                                      "--results-dir", result)
            self.assertEqual(folder_shadow.returncode, 0, folder_shadow.stderr + folder_shadow.stdout)
            self.assertEqual(len(json.loads((result / "shadow_compare.json").read_text())["books"]), 2)
            report = subprocess.run(["python3", str(ROOT / "tests/scripts/check_results.py"),
                                     "--file", str(result / "batch_results.csv")], capture_output=True, text=True)
            self.assertEqual(report.returncode, 0, report.stderr)
            self.assertIn("passed=1", report.stdout)

    def test_invalid_pdf_is_recorded(self):
        with tempfile.TemporaryDirectory() as tmp:
            result = Path(tmp) / "results"
            invalid = Path(tmp) / "bad.pdf"
            invalid.write_text("bad")
            run = self.call("run_single_book.sh", "--pdf", invalid, "--api", self.api,
                            "--results-dir", result)
            self.assertNotEqual(run.returncode, 0)
            self.assertEqual(json.loads((result / "single_book_results.json").read_text())["status"], "skipped")

    def test_failed_chunk_is_reported(self):
        with tempfile.TemporaryDirectory() as tmp:
            result = Path(tmp) / "results"
            pdf = Path(tmp) / "failed.pdf"
            pdf.write_bytes(PDF.read_bytes())
            run = self.call("run_single_book.sh", "--pdf", pdf, "--api", self.api,
                            "--results-dir", result)
            self.assertNotEqual(run.returncode, 0)
            row = json.loads((result / "single_book_results.json").read_text())
            self.assertIn("1 SFT chunk(s) failed", row["error"])

    def test_temporary_503_keeps_polling(self):
        with tempfile.TemporaryDirectory() as tmp:
            pdf = Path(tmp) / "flaky.pdf"
            pdf.write_bytes(PDF.read_bytes())
            run = self.call("run_single_book.sh", "--pdf", pdf, "--api", self.api,
                            "--poll", "0.01", "--results-dir", Path(tmp) / "results")
            self.assertNotEqual(run.returncode, 0)
            row = json.loads((Path(tmp) / "results/single_book_results.json").read_text())
            self.assertEqual(row["job_id"], "sample-flaky")
            self.assertIn("1 SFT chunk(s) failed", row["error"])
            self.assertEqual(API.flaky_requests, 2)

    def test_progress_identifies_sft_chunk_counts(self):
        self.assertEqual(RUNNER.progress_state({"status": "queued", "stages": []}),
                         (0, "queued for OCR"))
        self.assertEqual(RUNNER.progress_state({
            "status": "running",
            "stages": [{"name": "ocr", "status": "completed"},
                       {"name": "chunker", "status": "completed"}],
            "chunks": {"completed": 1, "running": 3},
        }), (2, "SFT 1/4 chunks"))

    def test_batch_runs_books_concurrently(self):
        with tempfile.TemporaryDirectory() as tmp:
            books = Path(tmp) / "books"
            books.mkdir()
            for name in ("one.pdf", "two.pdf"):
                (books / name).write_bytes(PDF.read_bytes())
            lock = threading.Lock()
            active = peak = 0
            original = RUNNER.run_book

            def fake_run(pdf, *_args, **_kwargs):
                nonlocal active, peak
                with lock:
                    active += 1
                    peak = max(peak, active)
                time.sleep(0.05)
                with lock:
                    active -= 1
                return {"pdf": str(pdf), "job_id": pdf.stem, "status": "completed",
                        "elapsed_seconds": 0.05, "stage_seconds": {}, "chunks": 0,
                        "sft_pairs": 0, "checksum": None, "error": None}

            RUNNER.run_book = fake_run
            old_argv = __import__("sys").argv
            try:
                __import__("sys").argv = ["book_runner.py", "batch", "--books-dir", str(books),
                                           "--results-dir", tmp, "--concurrency", "2"]
                self.assertEqual(RUNNER.main(), 0)
            finally:
                RUNNER.run_book = original
                __import__("sys").argv = old_argv
            self.assertEqual(peak, 2)
            self.assertEqual(len(list(csv.DictReader((Path(tmp) / "batch_results.csv").open()))), 2)


if __name__ == "__main__":
    unittest.main()
