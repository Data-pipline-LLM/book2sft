#!/usr/bin/env bash
set -euo pipefail
exec "$(dirname "$(realpath "$0")")/with_test_proxy.sh" python3 "$(dirname "$(realpath "$0")")/book_runner.py" shadow "$@"
