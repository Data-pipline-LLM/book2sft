"""Compare three real books on legacy and Rabbit stacks after env is ready."""

import argparse
import json
import sys
from pathlib import Path

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from tools.migration.live_llm_e2e import check_config, run


def compare(old: dict, new: dict) -> dict:
    differences = {
        key: abs(new[key] - old[key]) / max(old[key], 1) for key in ("chunks", "pairs")
    }
    return {
        "legacy_sha256": old["dataset_sha256"],
        "rabbit_sha256": new["dataset_sha256"],
        "checksum_equal": old["dataset_sha256"] == new["dataset_sha256"],
        "legacy_chunks": old["chunks"],
        "rabbit_chunks": new["chunks"],
        "legacy_pairs": old["pairs"],
        "rabbit_pairs": new["pairs"],
        "max_count_difference_pct": round(100 * max(differences.values()), 3),
        "accepted": all(value < 0.05 for value in differences.values()),
    }


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--pdfs", type=Path, nargs=3)
    parser.add_argument("--books-dir", type=Path, default=Path("tests/fixtures/books"))
    parser.add_argument("--env", type=Path, default=Path("deploy/env/ocr-worker.env"))
    parser.add_argument("--legacy-url", default="http://127.0.0.1:8088")
    parser.add_argument("--rabbit-url", default="http://127.0.0.1:18080")
    parser.add_argument("--timeout", type=int, default=7200)
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args(argv)
    pdfs = args.pdfs or sorted(args.books_dir.glob("*.pdf"))
    if not pdfs:
        parser.error(f"no PDFs found in {args.books_dir}")
    env_dir = args.env if args.env.is_dir() else args.env.parent
    if args.dry_run:
        print(
            json.dumps(
                {
                    "mode": "dry-run",
                    "pdfs": [str(path) for path in pdfs],
                    "env_dir": str(env_dir),
                    "legacy_url": args.legacy_url,
                    "rabbit_url": args.rabbit_url,
                }
            )
        )
        return 0
    for path in pdfs:
        if not path.is_file():
            parser.error(f"PDF not found: {path}")
    if args.timeout <= 0:
        parser.error("--timeout must be positive")
    try:
        check_config(env_dir)
    except ValueError as exc:
        print(f"SKIP: model/service env is not ready: {exc}")
        return 0
    rows = []
    for pdf in pdfs:
        results = []
        for base_url in (args.legacy_url, args.rabbit_url):
            with httpx.Client(
                base_url=base_url, timeout=60, follow_redirects=True
            ) as client:
                results.append(run(client, pdf, args.timeout, interval=5))
        rows.append((pdf.name, compare(*results)))
    print(
        "| Book | Legacy checksum | Rabbit checksum | Chunks old/new | Pairs old/new | Max count diff | Result |"
    )
    print("| --- | --- | --- | --- | --- | --- | --- |")
    for name, row in rows:
        print(
            f"| {name} | {row['legacy_sha256']} | {row['rabbit_sha256']} | {row['legacy_chunks']}/{row['rabbit_chunks']} | {row['legacy_pairs']}/{row['rabbit_pairs']} | {row['max_count_difference_pct']}% | {'PASS' if row['accepted'] else 'FAIL'} |"
        )
    return 0 if all(row["accepted"] for _, row in rows) else 1


if __name__ == "__main__":
    raise SystemExit(main())
