#!/usr/bin/env python3
"""Summarize standalone acceptance result JSON or CSV."""

import argparse
import csv
import json
from pathlib import Path


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--file", type=Path, required=True)
    parser.add_argument("--chart", action="store_true", help="save timings PNG if matplotlib is installed")
    args = parser.parse_args()
    if not args.file.is_file():
        parser.error(f"file not found: {args.file}")
    if args.file.suffix == ".csv":
        with args.file.open(newline="") as handle:
            rows = list(csv.DictReader(handle))
        for row in rows:
            print(f"{row['file']:32} {row['status']:12} {row['total_seconds']:>10}s  {row['error'] or ''}")
        print(f"total={len(rows)} passed={sum(r['status']=='completed' for r in rows)} failed={sum(r['status']!='completed' for r in rows)}")
        times = [(r["file"], float(r["total_seconds"])) for r in rows if r["status"] == "completed"]
    elif args.file.suffix == ".json":
        data = json.loads(args.file.read_text())
        rows = data.get("books", []) if "books" in data else [data]
        for row in rows:
            print(f"{row.get('pdf', ''):32} {row.get('status', 'pass' if row.get('pass') else 'fail'):12} {row.get('error') or ''}")
        print(f"total={len(rows)} passed={sum(r.get('status')=='completed' or r.get('pass') is True for r in rows)}")
        times = [(Path(r["pdf"]).name, r["elapsed_seconds"]) for r in rows if r.get("status") == "completed"]
    else:
        parser.error("expected a .json or .csv result file")
    if args.chart and times:
        try:
            import matplotlib.pyplot as plt
        except ImportError:
            print("chart skipped: matplotlib is not installed")
        else:
            plt.bar([x[0] for x in times], [x[1] for x in times])
            plt.ylabel("seconds")
            plt.xticks(rotation=30, ha="right")
            plt.tight_layout()
            output = args.file.with_suffix(".png")
            plt.savefig(output)
            print(f"chart: {output}")


if __name__ == "__main__":
    main()
