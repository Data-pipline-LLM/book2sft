# Book2SFT API usage

The operations API is served by `ops-api` and proxied by the frontend at:

```text
http://127.0.0.1:18080
```

`FRONTEND_PORT` changes the host port (default `18080`). Inside the Compose
network the API listens on `ops-api:8088`. The API also exposes FastAPI's
interactive OpenAPI pages at `/docs` when accessed directly.

All `/v1/` requests need authentication unless `OPS_TRUSTED_LOCAL_MODE=true` is
enabled for a private local test stack. The browser console is at `/` and
`/ops/`.

## Quick start

Check liveness and readiness:

```bash
export API=http://127.0.0.1:18080

curl -sS "$API/health"
# {"status":"alive"}

curl -sS "$API/ready"
# {"status":"ready"}  (or HTTP 503 with the reason)
```

Obtain a bearer token:

```bash
export TOKEN=$(curl -sS -X POST "$API/v1/auth/login" \
  -H 'Content-Type: application/json' \
  -d '{"user":"admin","password":"YOUR_PASSWORD"}' |
  python3 -c 'import json,sys; print(json.load(sys.stdin)["access_token"])')
```

Use the token on every authenticated call:

```bash
curl -sS "$API/v1/auth/me" -H "Authorization: Bearer $TOKEN"
```

Tokens are valid for one hour. Passwords must be 12 to 1024 characters.
Login is limited to 10 attempts per source IP per minute. Bootstrap the first
admin from a private terminal after migrations:

```bash
docker compose --env-file deploy/env/infra.env \
  -f deploy/compose.infra.yml -f deploy/compose.yml \
  run --rm ops-api python -m ops_api.cli bootstrap-admin admin
```

Roles are hierarchical:

| Role | Can do |
| --- | --- |
| `viewer` | Read job lists/details, stages, events, overview, analytics, live monitoring |
| `operator` | Viewer permissions plus upload/create jobs, control jobs, read chunks/attempts/errors/artifacts, and download artifacts |
| `admin` | Operator permissions plus users, retention policies/runs, disable recovery, and delete job metadata |

## Upload a book

Upload a PDF or OCR JSON through the compatibility endpoint. Use
`Idempotency-Key` so retries return the same job instead of creating duplicates.
Send exactly one of `pdf_file`, `ocr_file`, or `input_file`:

```bash
curl -sS -X POST "$API/v1/jobs" \
  -H "Authorization: Bearer $TOKEN" \
  -H "Idempotency-Key: upload-book-001" \
  -F "pdf_file=@/path/to/book.pdf" \
  -F "book_title=My Book" \
  -F "category=book" \
  -F "domain=general"
```

Response (`202 Accepted`):

```json
{
  "job_id": "8e2d8c2e-7a45-4f5d-9c35-0a7b3e6e8f10",
  "status": "queued",
  "input_type": "pdf",
  "ocr_skipped": false,
  "status_url": "/v1/jobs/8e2d8c2e-7a45-4f5d-9c35-0a7b3e6e8f10",
  "events_url": "/v1/jobs/8e2d8c2e-7a45-4f5d-9c35-0a7b3e6e8f10/events"
}
```

- Allowed extensions: `.pdf` and `.json`.
- OCR JSON must contain a nonempty `pages` array with at least one cell/block
  containing text.
- Upload size is limited by `MAX_UPLOAD_MB` (default 500).
- Submitting an OCR JSON marks `ocr_skipped: true`.
- If the workflow executor is unavailable, the request returns `503` and is not
  accepted.

Check status:

```bash
curl -sS "$API/v1/jobs/$JOB_ID" -H "Authorization: Bearer $TOKEN"
```

This compatibility response includes the legacy fields (`book_title`, `stage`,
`progress`, `result.downloads`, etc.) plus current job status, stages, and chunk
counts. Viewer requests do not receive sensitive configuration/error details.

Stream events:

```bash
curl -N "$API/v1/jobs/$JOB_ID/events" \
  -H "Authorization: Bearer $TOKEN"
# To resume from the last received event, add: -H "Last-Event-ID: $LAST_EVENT_ID"
```

The endpoint returns `text/event-stream`. Each event has an `id:` cursor; send it
back as `Last-Event-ID` to resume without replaying consumed events. Streams last
up to 300 seconds, emit periodic heartbeats, and allow up to 100 concurrent
connections (`429` when full).

Download a produced file:

```bash
curl -L -o sft_pairs.jsonl \
  "$API/v1/jobs/$JOB_ID/download/sft_pairs.jsonl" \
  -H "Authorization: Bearer $TOKEN"
```

The compatibility download endpoint redirects (`307`) to the corresponding
artifact URL. Typical names include `sft_pairs.jsonl`, `review_selected.pdf`, and
`review_all_evaluated.pdf`.

## Jobs and control

Create a metadata-only job (no file upload):

```bash
curl -sS -X POST "$API/v1/ops/jobs" \
  -H "Authorization: Bearer $TOKEN" \
  -H "Content-Type: application/json" \
  -H "Idempotency-Key: create-job-001" \
  -d '{"title":"My Book","config":{}}'
```

`title` is limited to 512 characters. The JSON-encoded `config` is limited to
64 KiB, and `book_id` is optional (max 36 characters). For file inputs, prefer
`POST /v1/jobs`.

List and inspect jobs:

```bash
curl -sS "$API/v1/ops/jobs?status=running&q=my&limit=50" \
  -H "Authorization: Bearer $TOKEN"

curl -sS "$API/v1/ops/jobs/$JOB_ID" -H "Authorization: Bearer $TOKEN"
```

List filters:

- `cursor` — opaque cursor from `next_cursor`
- `limit` — 1 to 200 (default 100)
- `status` — job status
- `q` — job ID, book ID, or title search (max 120 characters)
- `since`, `until` — created-time bounds as Unix epoch seconds
- `book_id` — exact book ID

Command a job:

```bash
curl -sS -X POST "$API/v1/ops/jobs/$JOB_ID/pause" \
  -H "Authorization: Bearer $TOKEN" \
  -H "Content-Type: application/json" \
  -H "Idempotency-Key: pause-$JOB_ID-1" \
  -d '{}'
```

Supported actions:

| Action | Role | Behavior |
| --- | --- | --- |
| `pause` | operator | Requests pause at a safe boundary |
| `resume` | operator | Resumes a paused resumable job |
| `cancel` | operator | Requests cancellation; supersedes pending pause/resume |
| `retry` | operator | Retries failed chunks/stages for a failed resumable job |
| `retry_chunk` | operator | Requeues one failed chunk; body `{"chunk_id":"..."}` |
| `archive` | operator | Marks a terminal job archived |
| `disable_recovery` | admin | Clears `resumable` on a terminal job |
| `delete` | admin | Soft-deletes terminal metadata after recovery is disabled |

Commands return `202 Accepted` once durably accepted, not when execution has
finished. Poll the job or inspect the command:

```bash
curl -sS "$API/v1/ops/commands/$COMMAND_ID" \
  -H "Authorization: Bearer $TOKEN"
```

`archive`, `disable_recovery`, and `delete` complete immediately. Other
commands are delivered through the outbox/RabbitMQ pipeline. Cancel sees a
higher revision/epoch so late worker results are fenced.

Bulk commands are available with a required `Idempotency-Key`:

```bash
curl -sS -X POST "$API/v1/ops/bulk" \
  -H "Authorization: Bearer $TOKEN" \
  -H "Content-Type: application/json" \
  -H "Idempotency-Key: bulk-cancel-001" \
  -d '{"job_ids":["JOB-ID-1","JOB-ID-2"],"action":"cancel"}'
```

`job_ids` accepts 1 to 100 IDs; actions are `pause`, `resume`, `cancel`,
`retry`, and `archive`. Each item returns `accepted`, `rejected`, or `conflict`
independently.

## Job details, chunks, attempts, and errors

These endpoints use cursor pagination (`cursor`, `limit` 1–200, default 100) and
return `{"items": [...], "next_cursor": null | "..."}`:

- `GET /v1/ops/jobs/{job_id}/stages` — stage rows and progress (viewer can read
  the progress-filtered view; checkpoints require operator/admin)
- `GET /v1/ops/jobs/{job_id}/chunks` — chunk states and references (operator)
- `GET /v1/ops/jobs/{job_id}/attempts` — attempt history (operator)
- `GET /v1/ops/jobs/{job_id}/events` — bounded state change events (viewer)
- `GET /v1/ops/jobs/{job_id}/artifacts` — artifact manifests (operator)
- `GET /v1/ops/jobs/{job_id}/errors` — failed attempts (operator)
- `GET /v1/ops/jobs/{job_id}/chunks/{chunk_id}` — chunk plus up to 100 attempt
  records and optional trace URL (operator)

## Artifacts and downloads

- `GET /v1/ops/artifacts/{artifact_id}` — stream the artifact as an attachment.
  The response includes `Content-Disposition`, `Content-Length`, and
  `X-Content-SHA256`. Returns `410` if expired or unavailable.
- `GET /v1/ops/artifacts/{artifact_id}/link` — return a short-lived direct
  storage URL (`{"url":"...","expires_in":60}`). Returns `503` if direct storage
  links are not configured.

Both require an operator-or-admin bearer token.

## Monitoring and analytics

All monitoring endpoints require only `viewer`:

| Endpoint | Purpose |
| --- | --- |
| `GET /v1/ops/overview` | Aggregate counts, chunk states, attempt totals, and ETA estimate |
| `GET /v1/ops/analytics` | Time-series rollups, rejection reasons, and duration histogram |
| `GET /v1/ops/live-pipeline` | Recent live book/job pipeline snapshot (`limit` default 50) |
| `GET /v1/ops/live-llm` | LLM caller capacity, queue, counters, and per-client metrics; `available:false` when unreachable |
| `GET /v1/ops/services` | Fleet, HTTP health probes, RabbitMQ queue depths/consumers, and telemetry |

`GET /v1/ops/analytics` accepts `since`/`until` Unix epoch seconds (default: last
24 hours; maximum window 366 days) and `max_points` from 10 to 1000 (default
240). When there is no data it returns `status: "no_data"` rather than inventing
values.

## Admin: users and retention

- `GET /v1/admin/users` — list user IDs, roles, and enabled flags
- `GET /v1/admin/retention/policies` — list retention policies
- `PUT /v1/admin/retention/policies` — set `{"category":"...","days":30,"enabled":true}`
  - categories: `temporary_files`, `job_metadata`, `chunk_inputs`,
    `chunk_outputs`, `task_details`, `error_logs`, `monitoring_events`,
    `generated_artifacts`, `completed_datasets`
  - `days` is 1 to 36500
- `PUT /v1/admin/retention/schedule` — set
  `{"enabled":true,"interval_seconds":3600}` (60 seconds to 31 days)
- `POST /v1/admin/retention/preview` — preview eligible artifacts and bytes
- `POST /v1/admin/retention/runs` — start a cleanup run:
  `{"dry_run":true}` (returns `202` and `run_id`)
- `GET /v1/admin/retention/runs` — cleanup run history
- `POST /v1/admin/retention/runs/{run_id}/{action}` — `pause`, `resume`, or
  `cancel` a running run
- `GET /v1/admin/audit` — bounded audit log

Cleanup is performed by the dedicated cleanup worker; the API only records
durable run intents and controls. Use `dry_run: true` first.

## Idempotency, errors, and safety

- `Idempotency-Key` is required on job creation, job commands, delete, and bulk
  actions. Keys must be 1–128 characters. Reusing the same actor/key/request
  returns the prior result; reusing it with a different request returns `409`.
- Uploads use `Idempotency-Key` when supplied, otherwise generate one internally;
  supply a key for safe client retries.
- All mutating command bodies are limited to 8192 bytes; the JSON body for
  `POST /v1/ops/jobs` is validated by its model limits above.
- Error responses are JSON with a `code` and/or `detail`:
  - `401` missing, invalid, or expired bearer token
  - `403` insufficient role
  - `404` missing job/artifact/command or unknown action
  - `409` idempotency conflict or invalid state transition
  - `410` expired/unavailable artifact
  - `413` command body too large
  - `415` unsupported upload file type
  - `422` validation error, invalid upload/cursor/query, or unsupported action
  - `429` SSE live connection capacity reached
  - `503` workflow executor unavailable, readiness failure, or direct storage
    link unavailable
- A `202` means durable acceptance, not completed execution. Check the job or
  command endpoint for the final state.
- `OPS_TRUSTED_LOCAL_MODE=true` bypasses token checks and grants admin to every
  request. Use it only on a private disposable stack; never expose it publicly.

See also [`API_CONTRACT.md`](API_CONTRACT.md) for the historical endpoint
contract and [`OPERATIONS_RUNBOOK.md`](OPERATIONS_RUNBOOK.md) for recovery and
retention procedures.
