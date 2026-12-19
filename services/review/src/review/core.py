"""Book-level selection and PDF generation from verified worker artifacts."""

import asyncio
import hashlib
import json
import os
import re
import sys
import tempfile
import uuid
from pathlib import Path


def get_verified(objects, bucket, manifest):
    key, expected, size = manifest["key"], manifest["sha256"], manifest["size"]
    if (
        not isinstance(key, str)
        or not isinstance(expected, str)
        or not isinstance(size, int)
        or isinstance(size, bool)
    ):
        raise ValueError("invalid artifact manifest")
    if (
        not re.fullmatch(r"[a-f0-9]{32}/[a-f0-9]{64}", key)
        or key.split("/")[-1] != expected
        or size < 0
    ):
        raise ValueError("invalid artifact manifest")
    body = objects.get_object(Bucket=bucket, Key=key)["Body"]
    digest, data = hashlib.sha256(), bytearray()
    try:
        for part in body.iter_chunks(chunk_size=1024 * 1024):
            data.extend(part)
            if len(data) > 500 * 1024 * 1024:
                raise ValueError("artifact exceeds 500 MiB")
            digest.update(part)
    finally:
        body.close()
    if digest.hexdigest() != expected or len(data) != size:
        raise ValueError("artifact checksum or size mismatch")
    return bytes(data)


def upload(objects, bucket, data):
    digest = hashlib.sha256(data).hexdigest()
    key = uuid.uuid4().hex + "/" + digest
    objects.put_object(
        Bucket=bucket, Key=key, Body=data, Metadata={"sha256": digest}, IfNoneMatch="*"
    )
    return {"key": key, "sha256": digest, "size": len(data)}


def pairs_from_results(results):
    candidates, all_pairs = [], []
    for chunk_id, result in results:
        if not isinstance(result, dict) or result.get("error"):
            continue
        for source in result.get("final_pairs", []) or []:
            if not isinstance(source, dict):
                continue
            pair = json.loads(json.dumps(source))
            pair.setdefault("book2sft", {}).update(
                {"source_chunk_id": chunk_id, "job_id": None}
            )
            all_pairs.append(pair)
            decision = pair.get("quality_decision", pair.get("final_decision"))
            if decision == "accept":
                pair["quality_decision"] = pair["final_decision"] = "accept"
                pair["selected_for_dataset"] = False
                pair.setdefault("source_pair", {}).setdefault(
                    "source_chunk_id", chunk_id
                )
                candidates.append(json.loads(json.dumps(pair)))
    return candidates, all_pairs


def jsonl(rows):
    return b"".join(
        json.dumps(row, ensure_ascii=False).encode() + b"\n" for row in rows
    )


def pair_question_answer(pair):
    for block in (
        pair.get("persian"),
        pair.get("english"),
        pair,
        pair.get("source_pair"),
    ):
        if not isinstance(block, dict):
            continue
        question = (
            block.get("question") or block.get("instruction") or block.get("prompt")
        )
        answer = block.get("response") or block.get("answer") or block.get("completion")
        if question and answer:
            return str(question), str(answer)
    return "", ""


async def render_pdf(chunks, pairs, title, *, include_rejected=False):
    with tempfile.TemporaryDirectory(prefix="book2sft-review-") as directory:
        root = Path(directory)
        (root / "chunks.jsonl").write_bytes(chunks)
        (root / "pairs.jsonl").write_bytes(jsonl(pairs))
        command = [
            sys.executable,
            "/app/tools/sft_jsonl_to_review_pdf_audit.py",
            "--chunks",
            str(root / "chunks.jsonl"),
            "--pairs",
            str(root / "pairs.jsonl"),
            "--output",
            str(root / "review.pdf"),
            "--book-title",
            title,
            "--language",
            "fa",
            "--include-reference-text",
        ]
        if include_rejected:
            command.append("--include-rejected")
        process = await asyncio.create_subprocess_exec(
            *command, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT
        )
        output, _ = await process.communicate()
        if process.returncode:
            raise RuntimeError(
                f"review PDF failed: {output[-4000:].decode(errors='replace')}"
            )
        return (root / "review.pdf").read_bytes()


async def execute(event, objects, bucket, client, sft_url, token):
    payload = event.payload
    if not payload.get("results") or len(payload["results"]) != payload.get(
        "chunk_count"
    ):
        raise ValueError("review input count mismatch")
    chunks = await asyncio.to_thread(
        get_verified, objects, bucket, payload["chunks_object"]
    )
    raw = []
    for item in payload["results"]:
        data = await asyncio.to_thread(get_verified, objects, bucket, item["artifact"])
        raw.append((item["chunk_id"], json.loads(data)))
    candidates, all_pairs = pairs_from_results(raw)
    config = payload["config"]
    title = payload["title"] or config.get("filename", "book.pdf")
    budget = int(os.getenv("SFT_BOOK_MAX_PAIRS", "0")) or max(
        1, len(raw) * int(os.getenv("SFT_MAX_PAIRS_PER_CHUNK", "12"))
    )
    if candidates:
        response = await client.post(
            sft_url.rstrip("/") + "/select_instruction_book",
            json={
                "book_id": title,
                "pairs": candidates,
                "max_pairs": budget,
                "max_per_concept": int(os.getenv("SFT_MAX_PER_CONCEPT", "2")),
            },
            headers={"X-Service-Token": token},
            timeout=3600,
        )
        response.raise_for_status()
        selection = response.json()
        selected = selection.get("selected_pairs", [])
        if not isinstance(selected, list):
            raise ValueError("selection response has no selected_pairs list")
    else:
        selection = {
            "book_id": title,
            "selected_pairs": [],
            "reason": "no_quality_pass_candidates",
        }
        selected = []
    files = {
        "sft/sft_raw_results.jsonl": jsonl([result for _, result in raw]),
        "sft/all_evaluated_pairs.jsonl": jsonl(all_pairs),
        "sft/quality_pass_candidates.jsonl": jsonl(candidates),
        "sft/sft_book_selection.json": json.dumps(
            selection, ensure_ascii=False
        ).encode(),
        "sft/sft_pairs.jsonl": jsonl(selected),
        "sft/sft_errors.jsonl": jsonl([]),
    }
    chunk_index = {}
    for line in chunks.splitlines():
        if line.strip():
            row = json.loads(line)
            for key in ("id", "original_id", "chunk_id"):
                if row.get(key):
                    chunk_index[str(row[key])] = row
    enriched, axolotl = [], []
    for pair in selected:
        source = (
            pair.get("source_pair") if isinstance(pair.get("source_pair"), dict) else {}
        )
        chunk_id = str(source.get("source_chunk_id") or pair.get("chunk_id") or "")
        row = chunk_index.get(chunk_id, {})
        enriched.append({"sft": pair, "chunk": row})
        question, answer = pair_question_answer(pair)
        if question and answer:
            axolotl.append(
                {
                    "messages": [
                        {"role": "user", "content": question},
                        {"role": "assistant", "content": answer},
                    ],
                    "metadata": {
                        "book": title,
                        "category": config.get("category", ""),
                        "chunk_id": chunk_id,
                        "page_start": row.get("ps"),
                        "page_end": row.get("pe"),
                        "page_labels": row.get("page_labels"),
                        "section": row.get("sec"),
                    },
                }
            )
    files["sft/sft_pairs_with_chunks.jsonl"] = jsonl(enriched)
    files["sft/sft_axolotl.jsonl"] = jsonl(axolotl)
    files["sft/sft_metrics.json"] = json.dumps(
        {
            "total_chunks": len(raw),
            "completed_chunks": len(raw),
            "selected_pairs": len(selected),
            "quality_pass_pairs": len(candidates),
        }
    ).encode()
    if selected:
        files["review/review_selected.pdf"] = await render_pdf(chunks, selected, title)
    if all_pairs:
        files["review/review_all_evaluated.pdf"] = await render_pdf(
            chunks, all_pairs, title, include_rejected=True
        )
    artifacts = {}
    for name, data in files.items():
        artifacts[name] = await asyncio.to_thread(upload, objects, bucket, data)
    return {
        "artifacts": artifacts,
        "selected_count": len(selected),
        "all_count": len(all_pairs),
        "chunk_count": len(raw),
    }
