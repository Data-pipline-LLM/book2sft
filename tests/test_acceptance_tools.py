import json
import subprocess
import sys

from tools.shadow.shadow_compare import compare


def test_real_book_dry_run_needs_no_pdf_or_llm(tmp_path):
    result = subprocess.run(
        [
            sys.executable,
            "tools/acceptance/real_book_runner.py",
            "--pdf",
            str(tmp_path / "book.pdf"),
            "--env",
            str(tmp_path / "ocr-worker.env"),
            "--dry-run",
        ],
        capture_output=True,
        text=True,
        check=True,
    )
    assert json.loads(result.stdout)["mode"] == "dry-run"


def test_shadow_dry_run_needs_no_pdf_or_llm(tmp_path):
    pdfs = [tmp_path / f"book-{index}.pdf" for index in range(3)]
    result = subprocess.run(
        [
            sys.executable,
            "tools/shadow/shadow_compare.py",
            "--pdfs",
            *map(str, pdfs),
            "--env",
            str(tmp_path / "ocr-worker.env"),
            "--dry-run",
        ],
        capture_output=True,
        text=True,
        check=True,
    )
    assert len(json.loads(result.stdout)["pdfs"]) == 3


def test_shadow_dry_run_reads_every_pdf_in_folder(tmp_path):
    for name in ("one.pdf", "two.pdf", "ignore.txt"):
        (tmp_path / name).write_text("fixture")
    result = subprocess.run(
        [
            sys.executable,
            "tools/shadow/shadow_compare.py",
            "--books-dir",
            str(tmp_path),
            "--dry-run",
        ],
        capture_output=True,
        text=True,
        check=True,
    )
    assert [str(tmp_path / name) for name in ("one.pdf", "two.pdf")] == json.loads(
        result.stdout
    )["pdfs"]


def test_shadow_threshold_uses_counts_and_reports_checksums():
    old = {"dataset_sha256": "a", "chunks": 100, "pairs": 100}
    new = {"dataset_sha256": "b", "chunks": 104, "pairs": 104}
    result = compare(old, new)
    assert result["accepted"] and not result["checksum_equal"]
    assert not compare(old, {**new, "pairs": 105})["accepted"]
