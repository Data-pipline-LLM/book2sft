# Phase 1 — operations API extraction

Status: completed for the requested `backend/ops` extraction on 2026-12-20.
Implementation commit: `ed1d44a`.

The operations API, persistence, migrations, retention, downloads, CLI,
telemetry and cleanup modules now live in
`services/ops-api/src/ops_api/`. The `backend/ops/` package contains only
Temporal workflow/worker/adapter modules and its optional legacy LLM gateway.
Those legacy modules import the operations package; the operations package
does not import a service or `backend.ops`. A root `ops_api` symlink makes
local imports resolve to the one service-owned source tree. Compose and both
operations Dockerfiles point to the relocated package.

Evidence:

- `reports/phase1/pytest-ops-move.txt`: 82 passed, 1 skipped, including six
  endpoint tests. The create → status → download test uses a local SQLite
  test database and a synthetic artifact; it does not claim model processing.
- `reports/phase1/golden-ops-move.txt`: local API golden matched baseline.
- `reports/phase1/black-ops-move.txt`: Black check passed.
- `reports/phase1/image-ops-move.txt`: independent ops-api image built; its
  package and frontend assets imported inside the image.

The existing legacy Temporal execution path remains until real-book cutover
is validated. The skipped native Temporal/PostgreSQL/S3 case still needs an
explicit isolated server environment.

Follow-up commit `9ffd8fc` fixed a container-only frontend path error found
on the first full Compose startup. A regression test covers the shallow image
path. The rebuilt disposable stack became healthy, and `/health`, `/ready`,
and `/v1/ops/jobs` returned 200 through the frontend. Evidence:
`reports/acceptance/{full-stack-smoke,pytest-full-stack-fix,golden-full-stack-fix}.txt`.
This verifies startup and read-only routes, not real-book behavior.
