#!/usr/bin/env bash
# One-command startup for the Book2SFT RabbitMQ pipeline stack.
#
# Usage:
#   ./scripts/start.sh              build images and start/rebuild the whole stack
#   ./scripts/start.sh --no-build   start without rebuilding images
#
# Safe to run from any directory. Never overwrites existing deploy/env/*.env
# files; missing ones are created from their *.env.example templates.
set -euo pipefail

repo=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)
cd "$repo"

usage() {
    echo "Usage: ./scripts/start.sh [--no-build]" >&2
    exit 2
}

build=1
for arg in "$@"; do
    case "$arg" in
        --no-build) build=0 ;;
        -h|--help) echo "Usage: ./scripts/start.sh [--no-build]"; exit 0 ;;
        *) usage ;;
    esac
done

if ! command -v docker >/dev/null 2>&1; then
    echo "Error: docker is not installed or not in PATH." >&2
    exit 1
fi
if ! docker compose version >/dev/null 2>&1; then
    echo "Error: docker compose (v2) is required." >&2
    exit 1
fi
if ! docker info >/dev/null 2>&1; then
    echo "Error: cannot reach the Docker daemon (is it running, and do you have permission?)." >&2
    exit 1
fi

if [[ ! -d deploy/env ]]; then
    echo "Error: deploy/env directory is missing." >&2
    exit 1
fi

shopt -s nullglob
for example in deploy/env/*.env.example; do
    target=${example%.example}
    if [[ ! -e $target ]]; then
        cp "$example" "$target"
        chmod 600 "$target"
        echo "Created $target from template (review credentials before starting a real job)."
    fi
done
shopt -u nullglob

if [[ ! -f deploy/env/infra.env ]]; then
    echo "Error: deploy/env/infra.env is missing." >&2
    exit 1
fi
if [[ ! -f docker-compose.yml ]]; then
    echo "Error: docker-compose.yml is missing." >&2
    exit 1
fi

compose=(docker compose --env-file deploy/env/infra.env -f docker-compose.yml)

# Fail early with a clear message if an env file or compose value is invalid.
if ! "${compose[@]}" config -q; then
    echo "Error: docker compose configuration is invalid (see above)." >&2
    exit 1
fi

if [[ $build == 1 ]]; then
    echo "Building images and starting the stack..."
    "${compose[@]}" up -d --build --wait
else
    echo "Starting the stack (no rebuild)..."
    "${compose[@]}" up -d --wait
fi

echo
"${compose[@]}" ps
echo
echo "Stack is up: http://127.0.0.1:${FRONTEND_PORT:-18080}/"
