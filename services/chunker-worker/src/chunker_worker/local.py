"""Run the supplied Persian semantic Chunker inside this worker."""

import os
import subprocess
import sys
import tempfile
from pathlib import Path


SOURCE = Path(__file__).with_name("source_v14.py")


def chunk(ocr_json: bytes) -> bytes:
    llm_url = os.environ["CHUNKER_LLM_URL"]
    if not llm_url:
        raise ValueError("CHUNKER_LLM_URL is required")
    with tempfile.TemporaryDirectory() as root:
        book = Path(root) / "book"
        output = Path(root) / "output"
        book.mkdir()
        (book / "ocr.json").write_bytes(ocr_json)
        command = [
            sys.executable,
            "-u",
            str(SOURCE),
            "--input-folders",
            str(book),
            "--output-root",
            str(output),
            "--workers",
            "1",
            "--preset",
            "sft_dpo_quality",
            "--output-mode",
            "minimal",
            "--force",
            "--llm-url",
            llm_url,
            "--llm-model",
            os.getenv("CHUNKER_LLM_MODEL", "auto"),
        ]
        result = subprocess.run(
            command, capture_output=True, text=True, timeout=7200, check=False
        )
        if result.returncode:
            raise RuntimeError(
                f"Chunker failed ({result.returncode}): {result.stdout[-4000:]} {result.stderr[-4000:]}"
            )
        files = list(output.glob("*/chunks.jsonl"))
        if len(files) != 1:
            raise RuntimeError(f"Chunker produced {len(files)} result files")
        data = files[0].read_bytes()
        if not data.strip():
            raise ValueError("Chunker produced no chunks")
        return data
