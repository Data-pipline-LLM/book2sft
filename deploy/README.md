# RabbitMQ application stack

`compose.infra.yml` provides PostgreSQL, RabbitMQ and MinIO. `compose.yml`
provides the application services. Docker build context is the repository root.
Each worker reads only its own queue and keeps a persistent SQLite outbox.

Copy each `deploy/env/*.env.example` to its matching `.env` file and replace
the example credentials. Configure `deploy/env/infra.env` for Compose variable
substitution. Set `COMPOSE_PROJECT_NAME` there to reuse an existing stack's
volumes. These real env files are ignored by Git. Set `LLM_BASE_URL`
and `LLM_API_KEY` in `deploy/env/llm-caller.env`, or use the per-profile
`LLM_CHUNKER_*` and `LLM_SFT_*` overrides. Set model names in the corresponding
worker env files. OCR uses the external `/ocr/pdf` service
configured by `OCR_ADDRESS` and `OCR_API_KEY` in `ocr-worker.env`; only Chunker
and SFT send model requests through `llm-caller`. For a local SOCKS test, set
`OCR_ADDRESS=192.168.130.77:8091` and
`OCR_PROXY_URL=socks5://host.docker.internal:1081` in the ignored OCR env and
use `tests/scripts/with_test_proxy.sh`. Its temporary relay forwards Docker
port 1081 to the host SOCKS proxy at `127.0.0.1:1080`. Production leaves
`OCR_PROXY_URL` unset and connects directly to its configured OCR address.
`USE_MOCK_MODEL=0` is required for SFT. Chunker and SFT no longer call external
Chunker or SFT HTTP services. The frontend proxies API requests directly to
`ops-api`. `llm-caller` is the only active model request gateway.

```sh
./scripts/start.sh              # build images and start/rebuild the whole stack
./scripts/start.sh --no-build   # start without rebuilding images
./scripts/stop.sh               # stop containers, preserving named volumes
```

`scripts/start.sh` creates any missing `deploy/env/*.env` from its example
template, passes `deploy/env/infra.env` to Compose automatically, runs
migrations and storage initialization, and waits for the stack to become healthy.
`scripts/stop.sh` brings the stack down without removing named volumes. Both
scripts are safe to run from any directory. For a local env-consistency check
without network calls, run `python -m tools.migration.live_llm_e2e`.

API usage is documented in [`../docs/API_USAGE.md`](../docs/API_USAGE.md).

The one-shot `ops-migrate` and `migrate` services must finish before Tracker
starts; `storage-init` ensures the MinIO bucket exists. Review
includes the existing PDF script and licensed DejaVu fonts. `frontend` is the
only application service with a host port (`FRONTEND_PORT`, default `18080`).
Do not run `docker compose down -v` on a stack with real data or pending worker
outboxes.

Before a real-book run, check service configuration without contacting the LLM:

```sh
python -m tools.migration.live_llm_e2e
```

This also checks that the RabbitMQ URLs and MinIO credentials in the ignored
service env files agree with `infra.env`; it reports variable names without
printing secret values. Keep `FRONTEND_PORT` on a free loopback port if 8080
is occupied.

Then run `python -m tools.migration.live_llm_e2e --pdf /path/to/book.pdf`.
Pass ten distinct PDF paths after `--pdf` for the ten-book acceptance run.
The script checks OCR through Publish, SFT fan-in, and the downloaded dataset
checksum. Use a representative book expected to yield accepted pairs.

`OPS_TRUSTED_LOCAL_MODE=true` is only suitable for a private disposable test
stack. The example disables it. After the database migrations, bootstrap the
first admin from a private terminal; the password is read without a command
line argument:

```sh
docker compose --env-file deploy/env/infra.env \
  -f deploy/compose.infra.yml -f deploy/compose.yml \
  run --rm ops-api python -m ops_api.cli bootstrap-admin admin
```

Open `/ops/` for the bearer-token operations console. Keep the frontend behind
TLS and an authenticated ingress before exposing it beyond localhost; the
original public monitoring UI does not yet present a login. The local
disposable Compose smoke and migration checks
are recorded in `reports/migration/{embedded-stack-smoke,empty-db-migration}.txt`.
