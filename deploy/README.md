# RabbitMQ application stack

`compose.infra.yml` provides PostgreSQL, RabbitMQ and MinIO. `compose.yml`
provides the application services. Docker build context is the repository root.
Each worker reads only its own queue. Three SFT worker containers have separate
persistent SQLite outbox volumes.

Copy each `deploy/env/*.env.example` to its matching `.env` file and replace
the example credentials. Configure `deploy/env/infra.env` for Compose variable
substitution. These real env files are ignored by Git. Set `CHUNKER_BASE_URL`,
`SFT_ORCHESTRATOR_BASE_URL`, and `LEGACY_API_URL` to the existing external
services; the examples use `host.docker.internal` on Linux. Keep the legacy
operations API running while existing jobs drain. `web-edge` proxies its public
API, so its availability still depends on that API.

```sh
docker compose --env-file deploy/env/infra.env \
  -f deploy/compose.infra.yml -f deploy/compose.yml build
docker compose --env-file deploy/env/infra.env \
  -f deploy/compose.infra.yml -f deploy/compose.yml up -d --wait
```

The one-shot `migrate` service must finish before Tracker starts. Review
includes the existing PDF script and licensed DejaVu fonts. `frontend` is the
only application service with a host port (`FRONTEND_PORT`, default `8080`).
Do not run `docker compose down -v` on a stack with real data or pending worker
outboxes.

The local stack build and full application startup were checked with
disposable credentials in `reports/migration/compose-app-build.txt` and
`reports/migration/compose-full-up.txt`. For that startup check, `web-edge`
used the Tracker `/health` endpoint as a temporary upstream health stub.
External AI services and the real legacy API were not exercised.
