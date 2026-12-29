# Migration phase report — gates open

## SFT duration and test model env (2026-12-21)

The user's completed job `e2025d0e-2ebe-4e8a-a403-798908feb7d9` produced
four chunks and two SFT pairs, but Tracker had inserted the SFT stage with
identical start and end timestamps. Its first real SFT attempt began 937.390
seconds before stage completion. Tracker now uses the earliest SFT attempt
timestamp, and migration `003_sft_stage_started.sql` corrected existing zero
duration rows in the disposable database. The public API and saved local test
result both report 937.390 seconds for that job.

The ignored OCR, Chunker, SFT and Caller env files were synchronized with the
model settings in root `.env`, without copying secrets into Git. The disposable
containers were recreated. The test proxy listeners were absent during this
check, so no new model request or full-book run was made.

## User book test follow-up (2026-12-21)

The frontend's nginx 1 MiB default caused HTTP 413 for a 1.6 MiB PDF; its
limit is now 500 MiB. An upload-shaped probe returned 404 from a nonexistent
API route, proving nginx accepted the body. The disposable caller reached
model metadata through the test-only SOCKS5 forwarder (HTTP 200). A one-page
job completed OCR and Chunker, then failed in SFT because the worker used a
stale model ID. The ignored SFT env was corrected, but the host proxy later
stopped, so post-correction full-book acceptance remains open. See
`reports/migration/user-book-failure-2026-12-21.md`.

## Full disposable stack after ops-api extraction (2026-12-20)

The first full Compose startup exposed eager evaluation of a source-tree
fallback path in `ops_api.web_routes`, which raised `IndexError` inside the
image. Commit `9ffd8fc` fixes it and adds a container-path regression test.
After rebuilding, all services became healthy and three read-only frontend
and ops routes returned 200. The full local suite reported 89 passed, 1
skipped; the golden matched. Evidence is in `reports/acceptance/`.
No book, OCR model, or LLM caller request was submitted.

## User-provided root model env: lightweight recheck (2026-12-20)

The ignored root `.env` was tested only through the temporary SOCKS5 proxy.
Its configured model was listed by `/v1/models` and one `max_tokens=1` chat
returned HTTP 200. The earlier timestamped backup still has a stale model
name; this new env avoids that mismatch. The full local suite reported 88
passed, 1 skipped and the golden matched. Evidence is in
`reports/acceptance/{root-env-model-probe,pytest-after-root-model-env,golden-after-root-model-env}.txt`.
No book, OCR model call, caller-mediated proxy call, cutover or production
configuration change occurred.

## Test-only model connection probe (2026-12-20)

The ignored timestamped model backup was read without logging secret values.
`GET /v1/models` through the user-specified SOCKS5 proxy returned 200. The
configured backup model was absent from that list and a bounded one-token
chat with its name returned 404. An explicit test-only fallback to a listed
model returned 200 for one token. `reports/acceptance/model-proxy-probe.txt`
records these outcomes. No book, stage pipeline or production proxy was run.

## Phase 2 local Docker and infra gate (2026-12-20)

Commit `b123257` records a successful build of all 11 service images,
healthy disposable PostgreSQL/RabbitMQ/MinIO startup and the env/Dockerfile
audit. `PHASE_2_FINAL.md` contains the evidence and deployment limits.
`WAITING_FOR_ENV.md` lists the actual caller and worker variables needed
before real-book testing. No LLM endpoint was contacted.

## Offline real-book and shadow test preparation (2026-12-20)

The acceptance runner and three-book shadow comparator reuse the existing
end-to-end API checker. Both `--dry-run` paths completed without PDFs, env
credentials or network access. The local suite reported 85 passed, 1 skipped;
the golden matched. Evidence is in `reports/acceptance/` and instructions in
`docs/TESTING_GUIDE.md`. Real model and shadow results are deferred until the
user fills model env files.

## Phase 1 operations API extraction (2026-12-20)

Commit `ed1d44a` moved the operations API, persistence and CLI to the
independent ops-api service package, leaving only legacy Temporal modules in
`backend/ops/`. Six HTTP endpoint checks include create, status and synthetic
artifact download. The complete local suite reported 82 passed, 1 skipped;
the golden matched and the independent image built. Evidence and limits are
in `PHASE_1_COMPLETION.md`.

## Operations bearer authentication (2026-12-19)

The existing `Auth` session implementation is now connected to the operations API. Production mode accepts Bearer tokens from `/v1/auth/login`; `/v1/auth/me` and `/v1/auth/logout` work, and the admin user listing is protected. The CLI has an interactive, one-time `bootstrap-admin` command. The existing trusted-local mode remains for the disposable stack. The operations console's static asset paths were corrected to `/ops/`. `reports/migration/pytest-auth.txt` records 67 passed, 1 infrastructure skip and a matching golden capture. `reports/migration/{auth-build,auth-stack-up,auth-stack-smoke,auth-postgres-live}.txt` records local image build, stack boot, static assets and a disposable PostgreSQL first-admin/login/logout flow. The temporary account was removed afterward. The original monitoring UI still lacks a login flow, and TLS/authenticated external ingress has not been validated; production cutover remains open.

## Tracker migration ledger (2026-12-19)

Tracker migrations now run under a PostgreSQL advisory transaction lock and record each SQL filename with its SHA-256 digest. A repeated run skips applied files; changed or unknown applied files fail. `reports/migration/tracker-ledger-build.txt` and `reports/migration/tracker-ledger-live.txt` show the rebuilt image, both migrations recorded in the disposable database, and a clean second run with two ledger entries. `reports/migration/pytest-tracker-ledger.txt` records 65 passed, 1 infrastructure skip and a matching golden capture. This hardens migration execution but does not close real-book or production cutover gates.

## Disposable resilience drills (2026-12-19)

`reports/migration/minio-restore-drill.txt` records export of a newly created test PDF object to a temporary local backup, deletion and recreation of only its disposable bucket, restore, and SHA-256 equality. `reports/migration/rabbit-restart-drill.txt` records one persistent message surviving a RabbitMQ container restart in a separate quorum test queue; the message was acknowledged and the queue removed. Tracker and workers remained running after the broker recovered. These drills do not establish restore of all production objects or recovery of an active processing job.

## Disposable stack recovery and offline credential audit (2026-12-19)

`reports/migration/image-env-audit.txt` records a local check of all ten application images: no service env file under each runtime application path and no secret-named image environment variable. This checks the built runtime images, not historical Git objects or every possible byte in image layers.

The disposable stack was found with PostgreSQL, RabbitMQ and MinIO stopped and application workers restarting. After restarting infra, `storage-init` returned S3 403 because ignored local service env credentials did not match `infra.env`; the service RabbitMQ URLs also disagreed. Only the disposable service env credentials were aligned locally; no LLM settings or persistent volumes were changed. The stack was recreated on loopback port 18080 and all running services recovered (`reports/migration/recovered-stack-local.txt`). Frontend `/health` and `/ready` returned 200. This is a startup recovery check, not a live-job chaos test.

`tools/migration/live_llm_e2e.py` now rejects RabbitMQ and MinIO credential mismatches offline without printing secrets. Its storage check no longer requires an S3 bucket from Publish, which does not use MinIO. `reports/migration/pytest-config-audit.txt` records 64 passed, 1 infrastructure skip and a matching golden capture. The actual config check stops at the still-unfilled OCR LLM URL, as requested; no LLM call occurred.

For a direct mapping to the original phases 0–7 and their open exit criteria, see `PHASE_STATUS_FA.md`. This report preserves the chronological evidence; local green checks do not imply completion of the original Definition of Done.

## Real-model acceptance runner prepared (2026-12-19)

CI commit `6f974c6` adds a workflow for the service test suite, local golden and all Compose image builds. A test now reads the tracked vendored request-control code, so CI does not depend on the ignored external checkout. `reports/migration/{pytest-ci-local,ci-local-build}.txt` records 64 passed, 1 infrastructure skip and all local images built. The remote CI workflow has not yet run, so the remote green gate remains unverified.

Commit `691a5d6` adds `tools/migration/live_llm_e2e.py`. Without `--pdf` it validates the gitignored service env files and makes no network requests. With one or more PDF paths it submits each through the public stack and checks OCR, Chunker, SFT fan-in, Review, Publish and the selected dataset checksum. `tests/test_live_llm_e2e.py` exercises configuration rejection and successful response checks with a mocked HTTP transport. `reports/migration/pytest-live-script.txt` records 64 passed, 1 infrastructure skip. No real LLM connection or book run was attempted in this phase; the real-model acceptance gate remains open until the user fills the LLM env files and runs the script.

## Embedded processors and stack boot (2026-12-19)

Metadata backup/restore on Rabbit-owned jobs initially failed because the outbox contains binary envelopes and timestamps. Commit `234cbb4` serializes those typed fields and restores them with checksum validation. `reports/migration/backup-restore-live.txt` records a successful drill between two disposable PostgreSQL databases; object bytes are outside this metadata backup and still require an object-store backup.

Commits `288131d`, `967218f`, `a688541`, `a784492`, and `d082cd5` run the operations API inside Compose, migrate an empty PostgreSQL database before Tracker, embed OCR/Chunker/SFT processing in separate queue workers, and perform book selection locally in Review. The copied Chunker file and 26 SFT files match the supplied source byte for byte. `reports/migration/empty-db-migration.txt` proves both migration jobs created required tables on a disposable empty database. `reports/migration/embedded-stack-smoke.txt` records frontend-to-edge API health, readiness, 404 and 422 status checks; its first frontend start hit occupied port 8080, then passed on loopback port 18080. `reports/migration/embedded-services-up.txt` records all workers starting without restart loops. `reports/migration/pytest-embedded.txt` has 62 passed, 1 infrastructure skip. `reports/migration/golden-embedded.txt` matches the local baseline. All four changed worker images and the operations API/Tracker images built locally.

The OCR source checkout contained only a call to a separate OCR HTTP service, so embedded OCR uses PyMuPDF text extraction and the configured vision LLM for image-only pages. Real LLM model quality, full book completion on these embedded processors, production authentication, load/chaos, shadow comparison, and Temporal/legacy retirement remain unverified. No production cutover occurred.

`reports/migration/embedded-ocr-live.txt` records a public PDF upload through Frontend, Web Edge, operations API, RabbitMQ, local OCR worker, Tracker and MinIO. OCR reached completed, then cancellation settled before queued Chunker work could run. This used embedded PDF text; scanned-page vision and downstream real model calls remain unverified.

## Rabbit command retry check (2026-12-19)

Tracker now consumes `command.retry` and `command.retry_chunk`, restores pending work from the previous epoch, and emits tasks using the new epoch, attempt, and idempotency key. A disposable PostgreSQL probe drove Chunker through three failures, issued an explicit retry, then verified the new task could claim while an old task could not. A second probe verified a failed SFT chunk could claim after `retry_chunk` in a new epoch. Evidence: `reports/migration/{stage-retry,lease-sweeper}-live.txt`. The service suite recorded 60 passed, 1 skipped in `reports/migration/pytest-full-retry.txt`; the local golden capture matched. Real external AI retry and cutover remain unverified.

## Repeated local acceptance (2026-12-19)

`reports/migration/ten-pdf-jobs-live.txt` records ten sequential PDF jobs on
the new Compose stack, each reaching completed through OCR, Chunker, two SFT
chunks, Review PDF and Publish. The first attempt failed because the example
worker env selected a different MinIO bucket than the disposable probe; after
aligning the test configuration, all ten passed. This is synthetic external
HTTP data and does not satisfy the ten *real-book* acceptance gate.

## Compose application progress (2026-12-19)

`deploy/compose.yml` now defines all new application containers, a one-shot
migration job, separate service env files and persistent worker outboxes.
Three SFT containers have separate outbox volumes. `reports/migration/compose-app-build.txt`
shows all nine application images built. `reports/migration/compose-full-up.txt`
shows every application service starting on the disposable infra stack with
healthy frontend, edge, Tracker API and LLM gateway. Public legacy API
behavior and real external AI services were outside this startup check.

## Rabbit pipeline progress (2026-12-19, full local path)

`reports/migration/pdf-to-publish-live.txt` records one disposable job that
started from a PDF and reached completed through OCR, Chunker, two SFT chunks,
book-level Review/PDF and Publish. `reports/migration/lease-sweeper-live.txt`
shows expired stage and SFT chunk claims republished from durable state and
claimed again. Commits `877feec` and `8ad3450` contain these checks. External
Chunker and SFT HTTP responses were synthetic fixtures; real model parity,
load and chaos gates remain open.

## Rabbit pipeline progress (2026-12-19)

Commits `173ac7a` and `e54ce2a` added independent Review and Publish workers.
`reports/migration/review-to-publish-live.txt` records book-level selection,
dataset artifacts, a rendered PDF and the Publish handoff. The disposable
two-chunk probe in `reports/migration/publish-complete-live.txt` reached a
completed job, a completed Publish stage and a book receipt. All external AI
HTTP responses were fixture data. `reports/migration/pytest-components.txt`
records 59 passed and one infrastructure skip; the local golden API capture
still matches baseline.

The local pipeline is now runnable through Publish, but real external AI
parity, full public download compatibility, shadow comparison, failure and
load drills, ten real books, and production cutover remain open. No production
traffic moved. Earlier progress notes below describe their state at the time.

## Rabbit pipeline progress (2026-12-18)

Commits `c55efd2`, `83fd8f7`, `801a3ec`, `06d2e1f`, `989573b`, and
`73b8e93` added fenced OCR and Chunker result acceptance, independent
Chunker and SFT queue workers, per-chunk SFT claims, and Tracker fan-in.
`reports/migration/ocr-to-chunker-live.txt`,
`reports/migration/chunker-to-sft-live.txt`,
`reports/migration/sft-to-review-live.txt`, and
`reports/migration/sft-two-chunk-live.txt` record disposable local stack
probes. The last probe completed two SFT chunks before scheduling Review.
`reports/migration/pytest-components.txt` records 55 passed and one
infrastructure skip; local API golden still matches baseline.

These probes use synthetic external HTTP fixtures. Review and Publish workers,
book-level SFT selection, complete public downloads, shadow comparisons,
cutover and retirement gates remain open. No production traffic moved.

## Incremental migration work (2026-12-18)

Rabbit ownership slice: schema version 3 records each job's engine without
changing public job rows. `reports/migration/owner-migration-live.txt` proves
historical rows backfill to Temporal; `reports/migration/command-live.txt`
proves a Rabbit-owned create writes a command outbox row atomically and the
Tracker container relays it. `reports/migration/tracker-command-live.txt`
proves the Tracker consumer schedules the first OCR task. The local cancel
probe in `reports/migration/cancel-live.txt` proves an active stage delays
final cancellation and a delayed create does not schedule OCR afterward.
These are local synthetic inputs; OCR workers and full-book publishing remain
open.

Later local recheck: `d9e12a0` formatted the existing Python tree with Black;
`reports/migration/pytest-after-black.txt` has 46 passed, 1 infrastructure
skip, `reports/migration/golden-after-black.txt` matches baseline, and
`reports/migration/black-check.txt` is green. The `baseline-pre-refactor` tag
points to `887bf2584c3c35c7f695fa8155466108162c2463`.

Disposable Compose stack `book2sft-migration-test` started with loopback-only
ports. `reports/migration/rabbit-live.txt` records quorum declaration,
confirmed publish/receive/ack and the 30-second TTL retry route; MinIO
checksum and PostgreSQL migration checks passed in their respective
`reports/migration/*-live.txt` files. These checks do not prove the new
application services run end to end.

The user authorized using the supplied Chunker `ocr-only` endpoint for the
separate OCR worker. Commits `d2653df`, `6f23ac7`, `61cad0e`, `f0794e9`,
`308d7bf`, `9d4a777`, `b2f38c1`, and `c24a6df` add a versioned message
envelope, external HTTP contracts, separate HTTP adapters for OCR/Chunker/SFT,
pure Tracker decisions, RabbitMQ quorum queue topology, and an infra Compose
definition. `python -m pytest -q services/ocr-worker/tests
services/chunker-worker/tests services/sft-worker/tests services/tracker/tests
tests` reported 46 passed, 1 skipped. `docker compose -f
deploy/compose.infra.yml config --quiet` passed with temporary local test
environment values.

These are incremental components, not a working RabbitMQ pipeline. Queue
consumers, transactional claims/outboxes, persistence integration, service
images, shadow comparisons and end-to-end stack tests remain open. No cutover
occurred; existing endpoints and Temporal path remain active.

Date: 2026-12-18. Source baseline: `887bf2584c3c35c7f695fa8155466108162c2463`. Phase 0 commits: `a7c5cf5` (stop tracking env snapshots), `bb025b8` (golden and guard checks). No baseline tag exists. The phase gate remains open.

Recheck at `cf4175bb55b602ecbe7656b694ced2b333d7f79f`: `reports/phase0/golden-recheck.txt` matched; `reports/phase0/pytest-recheck.txt` recorded 35 passed, 1 failed, 1 skipped; `reports/phase0/black-recheck.txt` recorded 39 files requiring formatting. The sibling `Data-construction-pipeline` checkout exists at `1bce138dffda1788643ed4ec474fb8d04c9d5c4e`, but its tree has no `services/ops_control.py`. No code or external contract was changed. Gate remains open; phase 1 is not started.

External history check: `services/ops_control.py` was added in `4b7f410`, reachable from `origin/feature/pipeline-edits`. The current checkout was left untouched. Phase 0 test details are in `PHASE_0_TEST_REPORT.md`.

Isolated revision check: `reports/phase0/pytest-compatible-external.txt` records 36 passed, 1 skipped with external commit `4b7f410`; `reports/phase0/golden-compatible-external.txt` records an exact local golden match. This does not close the native infrastructure or formatting gates.

User-authorized local pin: `external_codes/Data-construction-pipeline` is now at `4b7f4101e8dbffd9b8f5710a2282c7b83024133c`. `reports/phase0/pytest-pinned-external.txt` records 36 passed and 1 explicitly accepted infrastructure skip; `reports/phase0/golden-pinned-external.txt` matches. The phase gate remains open for other unmet Phase 0 checks, listed in `PHASE_0_TEST_REPORT.md`.

## Evidence and results

| Check | Result | Evidence |
| --- | --- | --- |
| Repository inventory | Source routes, containers and env names captured; deployed cron/systemd unknown | `INVENTORY.md`, `tools/golden/env_names.txt`, `reports/phase0/routes.txt` |
| Conda `base` Python full unittest suite | 34 run; 4 errors due to missing `fastapi`; 1 skipped native infrastructure test | `python -m unittest discover -s tests -v`; Python is `/home/seyed/anaconda3/bin/python` |
| Conda `base` API dependencies | Pinned `requirements.txt` installed with user authorization | `python -m pip install -r requirements.txt` |
| Conda `base` pytest suite after new guard tests | 35 passed, 1 failed, 1 skipped | `reports/phase0/pytest-base.txt` |
| Conda `base` unittest suite after new guard tests | 37 run; 1 error, 1 skipped | `reports/phase0/unittest-base.txt` |
| Local tests excluding absent external repository test | 35 passed, 1 skipped, 1 deselected | `reports/phase0/pytest-local.txt` |
| Documented `base_env` invocation | No `base_env` exists in `conda info --envs`; `conda run` also reports `NoWritableEnvsDirError` | `/tmp/book2sft-phase0-unittest.log` (local transient log) |
| Docker server | Version 29.2.1 when read outside sandbox; full Compose stack still blocked by absent sibling repositories | `docker info --format '{{.ServerVersion}}'` |
| Golden HTTP/SSE/download capture | Local ASGI baseline created and matched; HTTP SSE reconnect and live stack unverified | `tools/golden/baseline.json`, `reports/phase0/golden-verify.txt` |
| Scenario coverage | Existing unit tests cover late cancel, chunk retry, pause/resume, dry-run retention, backup/restore checksum and crash fencing; real worker interruption and migration parity remain unverified | `tests/test_ops.py`, `tests/test_workflow.py` |
| PostgreSQL schema dump | Captured from SQLAlchemy metadata | `reports/phase0/schema.sql` |
| Black check | Failed on 39 pre-existing files; no bulk rewrite made | `reports/phase0/black-check.txt` |
| Guard mutation checks | Five deliberate faults made five tests red | `reports/phase0/mutation-results.txt` |

The remaining failure reads `/home/seyed/code/Data-construction-pipeline/services/ops_control.py`, which is absent from this workspace. The skipped case requires isolated Temporal/PostgreSQL/S3 infrastructure. Golden diff: exact match on the local ops ASGI harness; live stack comparison unavailable. Rollback for `a7c5cf5`: restore Git tracking only after replacing sensitive values; local snapshot files remain on disk. Do not start phase 1.

Risk: `.env.staging.backup`, `.env.staging.before-generator-fix`, and `.env.staging.before-performance-fix` contained populated sensitive variables. `a7c5cf5` removed them from current Git tracking, but history still contains them. Their contents were not copied into this report. Rotate affected credentials before image work. The current environment cannot prove full phase 0 acceptance.
## LLM Caller increment (2026-12-20)

Commit `195133e` adds `services/llm-caller/`, which consumes durable
`q.llm.requests`, applies an
additive-increase/multiplicative-decrease concurrency window, isolates retries
in a local five-level feedback queue, and publishes confirmed responses to
worker-specific `q.llm.responses.*` queues before acknowledging requests.
OCR, Chunker and SFT retain their embedded processing logic and send model
calls through a local RabbitMQ bridge. The caller alone holds the upstream
model URL/key. Five attempts include the initial attempt. A worker crash or
caller crash can repeat a model call because delivery is at least once.

Evidence: `reports/migration/pytest-llm-caller.txt` (76 passed, 1 skipped),
`python -m tools.golden.capture` (local baseline matched), Compose config
validation, four image builds, and disposable startup of the caller plus OCR,
Chunker and three SFT workers. No real LLM request was sent. The first worker
startup attempt met a temporarily unhealthy Tracker; retry after Tracker
became healthy succeeded. The real-book, shadow, ten-book, cutover, retirement,
production and remote CI gates remain open.

A follow-up mocked-HTTP retry test verifies five total upstream attempts,
one final response, and no early Rabbit acknowledgement. Retry deliveries now
use a separate durable `q.llm.retry` queue and consumer channel so failed
calls cannot fill the primary queue's prefetch allowance. A failed retry
publication requeues the original delivery. The updated test result is in the
same pytest evidence file. Commit `eb3390b` records this retry isolation change. The rebuilt caller
image became healthy on the disposable stack, and RabbitMQ listed both
`q.llm.requests` and `q.llm.retry` as quorum queues in
`reports/migration/llm-retry-stack.txt`. No model call was made.
The offline acceptance script now accepts either a shared `LLM_BASE_URL` or
all three profile-specific caller URLs, matching the caller's runtime config.
