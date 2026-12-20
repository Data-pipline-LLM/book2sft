# RabbitMQ application stack

`compose.infra.yml` provides PostgreSQL, RabbitMQ and MinIO. `compose.yml`
provides the application services. Docker build context is the repository root.
Each worker reads only its own queue. Three SFT worker containers have separate
persistent SQLite outbox volumes.

Copy each `deploy/env/*.env.example` to its matching `.env` file and replace
the example credentials. Configure `deploy/env/infra.env` for Compose variable
substitution. These real env files are ignored by Git. Set `LLM_BASE_URL`
and `LLM_API_KEY` in `deploy/env/llm-caller.env`, or use the per-profile
`LLM_OCR_*`, `LLM_CHUNKER_*`, and `LLM_SFT_*` overrides. Set model names in
the corresponding worker env files. The workers send model requests through
RabbitMQ; only `llm-caller` connects to the model endpoint.
`USE_MOCK_MODEL=0` is required. The workers no longer call external OCR,
Chunker or SFT HTTP services. `web-edge` proxies the in-stack `ops-api`.

```sh
docker compose --env-file deploy/env/infra.env \
  -f deploy/compose.infra.yml -f deploy/compose.yml build
docker compose --env-file deploy/env/infra.env \
  -f deploy/compose.infra.yml -f deploy/compose.yml up -d --wait
```

The one-shot `ops-migrate` and `migrate` services must finish before Tracker
starts; `storage-init` ensures the MinIO bucket exists. Review
includes the existing PDF script and licensed DejaVu fonts. `frontend` is the
only application service with a host port (`FRONTEND_PORT`, default `8080`).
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
  run --rm ops-api python -m backend.ops.cli bootstrap-admin admin
```

Open `/ops/` for the bearer-token operations console. Keep the frontend behind
TLS and an authenticated ingress before exposing it beyond localhost; the
original public monitoring UI does not yet present a login. The local
disposable Compose smoke and migration checks
are recorded in `reports/migration/{embedded-stack-smoke,empty-db-migration}.txt`.
