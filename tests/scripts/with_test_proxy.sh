#!/usr/bin/env bash
set -euo pipefail

repo=$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)
[[ ${BOOK2SFT_TEST_PROXY_RELAY:-1} == 0 ]] && exec "$@"
proxy=''
env_file="$repo/deploy/env/llm-caller.env"
if [[ -f $env_file ]]; then
    while IFS='=' read -r key value; do
        [[ $key == ALL_PROXY ]] && proxy=$value
    done < "$env_file"
fi

# Only the disposable Docker test proxy needs a host-to-container relay.
case "$proxy" in
    socks5://host.docker.internal:*) ;;
    *) exec "$@" ;;
esac

relay_port=${proxy##*:}
[[ $relay_port =~ ^[0-9]+$ ]] || { echo 'Invalid test relay port in ALL_PROXY' >&2; exit 2; }
command -v docker >/dev/null || { echo 'Docker is required for the local test proxy' >&2; exit 2; }
command -v socat >/dev/null || { echo 'Install socat for the local test proxy' >&2; exit 2; }
host=${BOOK2SFT_TEST_SOCKS_HOST:-127.0.0.1}
port=${BOOK2SFT_TEST_SOCKS_PORT:-1080}
python3 -c 'import socket,sys
try:
    socket.create_connection((sys.argv[1],int(sys.argv[2])),2).close()
except OSError:
    sys.exit(1)' "$host" "$port" || {
    echo "Test SOCKS proxy is unavailable at $host:$port" >&2
    exit 2
}
caller=${BOOK2SFT_CALLER_CONTAINER:-book2sft-migration-test-llm-caller-1}
read -r gateway _ < <(docker exec "$caller" getent hosts host.docker.internal)
[[ $gateway =~ ^[0-9]+(\.[0-9]+){3}$ ]] || { echo 'Docker host gateway was not found' >&2; exit 2; }

socat "TCP-LISTEN:$relay_port,bind=$gateway,reuseaddr,fork" "TCP:$host:$port" 2>>"$repo/tests/results/test_proxy_relay.log" &
relay_pid=$!
trap 'kill "$relay_pid" 2>/dev/null || true' EXIT
sleep 0.3
kill -0 "$relay_pid" 2>/dev/null || { echo 'Test proxy relay could not start' >&2; exit 2; }
docker exec "$caller" python -c '
import os, sys, httpx
root = os.environ["LLM_BASE_URL"].rstrip("/")
url = (root if root.endswith("/v1") else root + "/v1") + "/models"
try:
    response = httpx.get(url, headers={"Authorization": "Bearer " + os.getenv("LLM_API_KEY", "")}, timeout=10)
    sys.exit(0 if response.status_code == 200 else 1)
except httpx.HTTPError:
    sys.exit(1)
' || { echo 'LLM Caller cannot reach model metadata through the test proxy' >&2; exit 2; }
"$@"
