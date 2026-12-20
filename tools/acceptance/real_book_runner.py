"""Run one real book through the Rabbit stack when model env is ready."""

import argparse
import json
import sys
from pathlib import Path

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from tools.migration.live_llm_e2e import check_config, run


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--pdf", type=Path, required=True)
    parser.add_argument("--env", type=Path, default=Path("deploy/env/ocr-worker.env"))
    parser.add_argument("--base-url", default="http://127.0.0.1:8080")
    parser.add_argument("--timeout", type=int, default=7200)
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args(argv)
    env_dir = args.env if args.env.is_dir() else args.env.parent
    if args.dry_run:
        print(
            json.dumps(
                {
                    "mode": "dry-run",
                    "pdf": str(args.pdf),
                    "env_dir": str(env_dir),
                    "base_url": args.base_url,
                }
            )
        )
        return 0
    if not args.pdf.is_file():
        parser.error(f"PDF not found: {args.pdf}")
    if args.timeout <= 0:
        parser.error("--timeout must be positive")
    try:
        check_config(env_dir)
    except ValueError as exc:
        print(f"SKIP: model/service env is not ready: {exc}")
        return 0
    with httpx.Client(
        base_url=args.base_url, timeout=60, follow_redirects=True
    ) as client:
        result = run(client, args.pdf, args.timeout, interval=5)
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
