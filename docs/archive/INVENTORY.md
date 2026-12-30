# Repository inventory

Baseline source snapshot: `887bf2584c3c35c7f695fa8155466108162c2463` (2026-12-18); route/env evidence commit `bb025b8`. The first sections record the baseline. The current migration layout is summarized below. This inventories repository declarations, not deployed services. Values of environment variables are deliberately omitted.

## HTTP surface

| Entry point | Routes |
| --- | --- |
| `backend/main.py` (legacy) | `GET /health`, `GET /ready`, `GET /`, `POST /v1/jobs`, `GET /v1/jobs/{job_id}`, `/events`, `/download/{artifact}`, `GET /v1/monitoring/jobs`, `/overview`, `/jobs/{job_id}`, `/jobs/{job_id}/errors` |
| `backend/ops/api.py` | `GET /health`, `GET /ready`; ops overview, jobs list/create/detail/action/delete, commands, artifacts and link; admin retention policies, schedule, preview, runs and run actions |
| `backend/ops/web_routes.py` | original UI and compatible `/v1/jobs` submit/detail/events/download; ops stages, errors, chunk detail, analytics, live pipeline, live LLM, services, bulk |
| `backend/ops/llm_gateway.py` | `GET /health`, `GET /ready`, `GET /internal/metrics`; proxy routes registered programmatically (inspect before refactor) |

The exact mounted ops route list is in `reports/phase0/routes.txt`. `API_CONTRACT.md` describes the public ops contract but predates later additions. The gateway additionally proxies `/v1/{path:path}` via `app.api_route`.

## Containers and execution

| File | Role |
| --- | --- |
| `Dockerfile` | legacy API |
| `Dockerfile.operations` | ops API/worker image |
| `Dockerfile.operations.retention` | retention image |
| `docker-compose.yml` | legacy `book2sft` |
| `compose.task2.yml` | postgres, temporal-db, temporal, minio, migrate, storage-init, llm-gateway, api, worker, cleanup, chunker, orchestrator, generator, assessment, quality, optional collector |
| `compose.task2.settings.yml` | generation service overrides |
| `compose.task2.langfuse.yml` | observability override |
| `compose.task2.settings.yml.before-generator-fix` | historical snapshot; not a launch target |

Worker and scheduled entry points: `backend/main.py` in-process `JobManager`; `backend/ops/worker.py` Temporal worker; `backend/ops/outbox.py` dispatcher; `backend/ops/cleanup_worker.py` retention worker and schedule; `backend/ops/cli.py` migration, backup/restore and import; `backend/ops/activities.py` stage activities. No repository cron definition was found; server cron/systemd must be inventoried separately before cutover.

## Environment declarations

Templates: `.env.example`, `.env.staging.example`. Local files present: `.env.staging.backup`, `.env.staging.before-generator-fix`, `.env.staging.before-performance-fix`; these had populated sensitive variables and were removed from Git tracking in `a7c5cf5` while left on disk. Git history still contains them. `.gitignore` now excludes future snapshots; `.dockerignore` excludes `.env.*` build context. Compose variable names and Python `os.getenv` names are enumerated in `tools/golden/env_names.txt`; this list contains names only.

## Scope and compatibility risks

Moving imports touches tests, Compose commands, Docker COPY paths, frontend static paths, CLI invocations and the legacy API. File storage and operational database state must not be deleted. The legacy and ops paths can coexist, so ownership per job must be preserved during later cutover.

## Current migration layout (2026-12-19)

`deploy/compose.infra.yml` starts PostgreSQL, RabbitMQ and MinIO. `deploy/compose.yml` starts the operations API, Web Edge, Tracker, OCR, Chunker, SFT, Review, Publish, LLM Gateway and Frontend, plus migration and bucket initialization jobs. Each application has a Dockerfile under `services/` and an env template under `deploy/env/`. The real env files are ignored by Git. `packages/contracts/` holds the versioned message envelope. The operations API still uses compatible `backend/ops/` code; Temporal and the legacy API remain in the repository pending verified cutover.

OCR extracts PDF text locally and uses a vision LLM for image-only pages. Chunker and SFT execute copies of the supplied processors in their own workers. Review selects locally. Their former external OCR/Chunker/SFT HTTP contracts are historical and documented in `docs/EXTERNAL_CONTRACTS.md`; the embedded workers require LLM endpoints. The offline config and real-book acceptance runner is `tools/migration/live_llm_e2e.py`. Deployment inventory, production authentication, real model acceptance and Temporal drain remain open.
