#!/usr/bin/env bash
# Stop the Book2SFT RabbitMQ pipeline stack without removing named volumes.
#
# Usage:
#   ./scripts/stop.sh
set -euo pipefail

repo=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)
cd "$repo"

usage() {
    echo "Usage: ./scripts/stop.sh" >&2
    exit 2
}

for arg in "$@"; do
    case "$arg" in
        -h|--help)
            echo "Usage: ./scripts/stop.sh"
            exit 0
            ;;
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
if [[ ! -f deploy/env/infra.env ]]; then
    echo "Error: deploy/env/infra.env is missing." >&2
    exit 1
fi
if [[ ! -f docker-compose.yml ]]; then
    echo "Error: docker-compose.yml is missing." >&2
    exit 1
fi

compose=(docker compose --env-file deploy/env/infra.env -f docker-compose.yml)

if ! "${compose[@]}" config -q; then
    echo "Error: docker compose configuration is invalid (see above)." >&2
    exit 1
fi

"${compose[@]}" down

echo
echo "Stack stopped. Named Docker volumes and data were preserved."
