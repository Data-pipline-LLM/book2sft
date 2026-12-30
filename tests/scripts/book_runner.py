#!/usr/bin/env python3
"""Standalone PDF acceptance runner. Requires Python 3 and curl."""

import argparse
import csv
from concurrent.futures import ThreadPoolExecutor, as_completed
import hashlib
import json
import logging
import os
import subprocess
import sys
import time
import uuid
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

try:
    from tqdm import tqdm
except ImportError:
    tqdm = None

ROOT = Path(__file__).resolve().parents[2]
DEFAULT_RESULTS = ROOT / "tests/results"
STAGES = ("ocr", "chunker", "sft", "review", "publish")


class TransientAPIError(RuntimeError):
    pass


def progress_state(job):
    done = {row["name"] for row in job.get("stages", []) if row.get("status") == "completed"}
    current = next((name for name in STAGES if name not in done), "completed")
    counts = job.get("chunks") or {}
    if current == "sft" and counts:
        total = sum(counts.values())
        label = f"SFT {counts.get('completed', 0)}/{total} chunks"
    else:
        label = current.upper() if current != "completed" else "completed"
    if job.get("status") == "queued" and not done:
        label = "queued for OCR"
    if job.get("status") in {"failed", "cancelled"}:
        label = f"{job['status']}: {label}"
    return len(done), label


def log_setup(path):
    path.parent.mkdir(parents=True, exist_ok=True)
    logging.basicConfig(filename=path, level=logging.INFO,
                        format="%(asctime)s %(levelname)s %(message)s", force=True)


def request(api, path, token, timeout=30):
    headers = {"Authorization": f"Bearer {token}"} if token else {}
    try:
        with urlopen(Request(api.rstrip("/") + path, headers=headers), timeout=timeout) as response:
            return response.read(), response.headers
    except HTTPError as exc:
        error = TransientAPIError if exc.code in {502, 503, 504} else RuntimeError
        raise error(f"HTTP {exc.code} on {path}: {exc.read(300).decode(errors='replace')}") from exc
    except URLError as exc:
        raise TransientAPIError(f"API unavailable at {api}: {exc.reason}") from exc
    except TimeoutError as exc:
        raise TransientAPIError(f"API timed out at {api}: {exc}") from exc


def json_get(api, path, token):
    return json.loads(request(api, path, token)[0])


def upload(api, pdf, token):
    # curl streams the file, so large books do not fill Python memory.
    args = ["curl", "--silent", "--show-error", "--noproxy", "localhost,127.0.0.1", "--max-time", "120", "--write-out", "\n%{http_code}",
            "--form", f"pdf_file=@{pdf};type=application/pdf", "--header", f"Idempotency-Key: test-{uuid.uuid4().hex}",
            api.rstrip("/") + "/v1/jobs"]
    if token:
        if "\n" in token or "\r" in token:
            raise ValueError("invalid OPS_API_TOKEN")
        # Keep the bearer token out of process arguments.
        config = 'header = "Authorization: Bearer ' + token.replace('\\', '\\\\').replace('"', '\\"') + '"\n'
        args[1:1] = ["--config", "-"]
    else:
        config = ""
    result = subprocess.run(args, input=config, text=True, capture_output=True, timeout=130)
    if result.returncode:
        raise RuntimeError(f"API upload failed: {result.stderr.strip()[:300]}")
    body, status = result.stdout.rsplit("\n", 1)
    if status != "202":
        raise RuntimeError(f"API upload HTTP {status}: {body[:300]}")
    return json.loads(body)["job_id"]


def valid_pdf(pdf):
    if not pdf.is_file() or pdf.suffix.lower() != ".pdf" or pdf.stat().st_size <= 8:
        return False
    with pdf.open("rb") as stream:
        return stream.read(5) == b"%PDF-"


def count_chunks(api, jid, token):
    count, cursor = 0, None
    while True:
        query = urlencode({"limit": 200, **({"cursor": cursor} if cursor else {})})
        page = json_get(api, f"/v1/ops/jobs/{jid}/chunks?{query}", token)
        count += len(page["items"])
        cursor = page.get("next_cursor")
        if not cursor:
            return count


def run_book(pdf, api, token, timeout, interval, results, progress=True):
    started = time.monotonic()
    bar = None
    last_progress = None
    record = {"pdf": str(pdf), "job_id": None, "status": "failed", "stage_seconds": {},
              "chunks": 0, "sft_pairs": 0, "checksum": None, "download_url": None, "error": None}
    try:
        if not valid_pdf(pdf):
            record["status"] = "skipped"
            raise ValueError(f"invalid or missing PDF: {pdf}")
        bar = tqdm(total=len(STAGES), desc=pdf.name, unit="stage", leave=True) if tqdm and progress else None
        if bar:
            bar.set_postfix_str("uploading")
        else:
            print(f"{pdf.name}: uploading", file=sys.stderr, flush=True)
        logging.info("upload %s to %s", pdf, api)
        jid = upload(api, pdf, token)
        record["job_id"] = jid
        logging.info("job %s submitted", jid)
        deadline = time.monotonic() + timeout
        while True:
            try:
                job = json_get(api, f"/v1/ops/jobs/{jid}", token)
            except TransientAPIError as exc:
                logging.warning("job %s status temporarily unavailable: %s", jid, exc)
                if time.monotonic() >= deadline:
                    raise TimeoutError(f"job {jid} status unavailable after {timeout}s") from exc
                if bar:
                    bar.set_postfix_str("API unavailable; retrying")
                time.sleep(min(interval, max(0, deadline - time.monotonic())))
                continue
            status = job["status"]
            logging.info("job %s status %s", jid, status)
            completed, label = progress_state(job)
            if label != last_progress:
                logging.info("job %s progress %s", jid, label)
            if bar:
                bar.update(max(0, completed - bar.n))
                bar.set_postfix_str(label)
            elif label != last_progress:
                print(f"{pdf.name}: {label}", file=sys.stderr, flush=True)
            last_progress = label
            if status in {"completed", "failed", "cancelled"}:
                break
            if time.monotonic() >= deadline:
                raise TimeoutError(f"job {jid} timed out after {timeout}s")
            time.sleep(min(interval, max(0, deadline - time.monotonic())))
        record["status"] = status
        stage_rows = json_get(api, f"/v1/ops/jobs/{jid}/stages", token)["items"]
        record["stage_seconds"] = {row["name"]: round(row["ended"] - row["started"], 3)
                                   for row in stage_rows if row.get("name") in STAGES
                                   and isinstance(row.get("started"), (int, float))
                                   and isinstance(row.get("ended"), (int, float))}
        if status != "completed":
            failed = [row["name"] for row in stage_rows if row.get("status") == "failed"]
            failed_chunks = (job.get("chunks") or {}).get("failed", 0)
            detail = job.get("error") or job.get("error_code") or (
                f"stage {', '.join(failed)} failed; inspect that worker's logs" if failed else "inspect job events and worker logs"
            )
            if failed_chunks and not (job.get("error") or job.get("error_code")):
                detail = f"{failed_chunks} SFT chunk(s) failed; inspect sft-worker logs"
            raise RuntimeError(f"job {jid} ended as {status}: {detail}")
        record["chunks"] = count_chunks(api, jid, token)
        path = f"/v1/jobs/{jid}/download/sft_pairs.jsonl"
        body, headers = request(api, path, token, timeout=120)
        digest = hashlib.sha256(body).hexdigest()
        expected = headers.get("X-Content-SHA256")
        if expected and expected != digest:
            raise RuntimeError(f"download checksum mismatch for job {jid}")
        record["sft_pairs"] = sum(bool(line.strip()) for line in body.splitlines())
        record["checksum"] = digest
        record["download_url"] = api.rstrip("/") + path
        output = results / "downloads" / f"{jid}.jsonl"
        output.parent.mkdir(parents=True, exist_ok=True)
        output.write_bytes(body)
        logging.info("job %s complete; chunks=%d pairs=%d sha256=%s", jid, record["chunks"], record["sft_pairs"], digest)
    except Exception as exc:
        record["error"] = str(exc)
        logging.error("%s: %s", pdf, exc)
        if bar:
            bar.set_postfix_str(record["status"] if record["status"] == "skipped" else "failed")
    finally:
        if bar:
            bar.close()
    record["elapsed_seconds"] = round(time.monotonic() - started, 3)
    return record


def save(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="mode", required=True)
    for mode in ("single", "batch", "shadow"):
        p = sub.add_parser(mode)
        p.add_argument("--api", default="http://localhost:18080")
        p.add_argument("--timeout", type=int, default=7200)
        p.add_argument("--poll", type=float, default=5)
        p.add_argument("--results-dir", type=Path, default=DEFAULT_RESULTS)
        if mode == "single":
            p.add_argument("--pdf", type=Path, default=ROOT / "tests/fixtures/books/book1.pdf")
        elif mode == "batch":
            p.add_argument("--books-dir", type=Path, default=ROOT / "tests/fixtures/books")
            p.add_argument("--concurrency", type=int, default=3)
        else:
            p.add_argument("--books-dir", type=Path, default=ROOT / "tests/fixtures/books")
            for n in (1, 2, 3):
                p.add_argument(f"--pdf{n}", type=Path)
            p.add_argument("--temporal-api", required=True)
            p.add_argument("--rabbit-api", required=True)
    args = parser.parse_args()
    if args.timeout <= 0 or args.poll <= 0:
        parser.error("--timeout and --poll must be positive")
    if args.mode == "batch" and not 1 <= args.concurrency <= 32:
        parser.error("--concurrency must be 1..32")
    results = args.results_dir.resolve()
    log_setup(results / f"run_{'single_book' if args.mode == 'single' else 'batch_test' if args.mode == 'batch' else 'shadow_compare'}.log")
    token = os.environ.get("OPS_API_TOKEN", "")
    if args.mode == "single":
        row = run_book(args.pdf, args.api, token, args.timeout, args.poll, results)
        save(results / "single_book_results.json", row)
        print(json.dumps(row, ensure_ascii=False))
        return 0 if row["status"] == "completed" else 1
    if args.mode == "batch":
        books = sorted(args.books_dir.glob("*.pdf")) if args.books_dir.is_dir() else []
        batch_bar = tqdm(total=len(books), desc="Books", unit="book") if tqdm and books else None
        path = results / "batch_results.csv"
        with path.open("w", newline="") as handle:
            writer = csv.DictWriter(handle, fieldnames=["file", "job_id", "status", "total_seconds", "ocr_seconds", "chunker_seconds", "sft_seconds", "chunks", "sft_pairs", "checksum", "error"])
            writer.writeheader()
            rows = []
            with ThreadPoolExecutor(max_workers=args.concurrency) as pool:
                futures = {pool.submit(run_book, pdf, args.api, token, args.timeout, args.poll, results, False): pdf for pdf in books}
                for future in as_completed(futures):
                    pdf, row = futures[future], future.result()
                    rows.append(row)
                    writer.writerow({"file": pdf.name, "job_id": row["job_id"], "status": row["status"], "total_seconds": row["elapsed_seconds"],
                                 "ocr_seconds": row["stage_seconds"].get("ocr"), "chunker_seconds": row["stage_seconds"].get("chunker"),
                                 "sft_seconds": row["stage_seconds"].get("sft"), "chunks": row["chunks"], "sft_pairs": row["sft_pairs"],
                                 "checksum": row["checksum"], "error": row["error"]})
                    handle.flush()
                    if batch_bar:
                        batch_bar.update(1)
                        batch_bar.set_postfix_str(f"{pdf.name}: {row['status']}")
                    else:
                        print(f"{pdf.name}: {row['status']}", flush=True)
        if batch_bar:
            batch_bar.close()
        passed = [r for r in rows if r["status"] == "completed"]
        print(f"total={len(rows)} passed={len(passed)} failed={len(rows)-len(passed)} mean_seconds={round(sum(r['elapsed_seconds'] for r in passed)/len(passed), 3) if passed else 'n/a'}")
        return 0 if rows and len(passed) == len(rows) else 1
    comparisons = []
    selected = (args.pdf1, args.pdf2, args.pdf3)
    if any(selected) and not all(selected):
        parser.error("provide all three --pdfN paths or use --books-dir")
    books = list(selected) if all(selected) else sorted(args.books_dir.glob("*.pdf")) if args.books_dir.is_dir() else []
    if not books:
        parser.error(f"no PDFs found in {args.books_dir}")
    if args.temporal_api.rstrip("/") == args.rabbit_api.rstrip("/"):
        parser.error("Temporal and Rabbit APIs must be different endpoints")
    for label, url in (("Temporal", args.temporal_api), ("Rabbit", args.rabbit_api)):
        try:
            request(url, "/health", token, timeout=5)
        except RuntimeError as exc:
            parser.error(f"{label} API is unavailable at {url}: {exc}")
    shadow_bar = tqdm(total=len(books), desc="Shadow pairs", unit="book") if tqdm else None
    for pdf in books:
        old = run_book(pdf, args.temporal_api, token, args.timeout, args.poll, results / "temporal")
        new = run_book(pdf, args.rabbit_api, token, args.timeout, args.poll, results / "rabbit")
        def diff(key):
            a, b = old[key], new[key]
            return round(abs(a-b) / max(a, b, 1) * 100, 3)
        delta = {"chunks": diff("chunks"), "sft_pairs": diff("sft_pairs")} if old["status"] == new["status"] == "completed" else None
        comparisons.append({"pdf": str(pdf), "temporal": old, "rabbit": new, "difference_percent": delta,
                            "pass": delta is not None and all(x < 5 for x in delta.values())})
        if shadow_bar:
            shadow_bar.update(1)
            shadow_bar.set_postfix_str(f"{pdf.name}: {'pass' if comparisons[-1]['pass'] else 'fail'}")
        else:
            print(f"{pdf.name}: {'pass' if comparisons[-1]['pass'] else 'fail'}", flush=True)
    if shadow_bar:
        shadow_bar.close()
    report = {"status": "pass" if all(row["pass"] for row in comparisons) else "fail", "books": comparisons,
              "note": "Checksums are reported; model output may vary, so counts determine the <5% threshold."}
    save(results / "shadow_compare.json", report)
    return 0 if report["status"] == "pass" else 1


if __name__ == "__main__":
    sys.exit(main())
