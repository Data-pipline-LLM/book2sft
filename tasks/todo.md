# Book2SFT implementation tasks

Each task is a focused reviewable change. Run the existing suite with `python -m unittest discover -s tests -v` in the project environment unless its task specifies a different check.

## Phase 1 — establish truth

- [ ] **1. Inventory running paths and artifacts.** Map each deployed entry point, Compose file, Dockerfile, volume, job state, API consumer, and external service version. **Accept:** a deployment/data ownership table and a list of files safe/unsafe to remove. **Verify:** compare against live read-only service/container configuration and a sample of job IDs. **Depends:** none. **Likely files:** `docs/DEPLOYMENT.md`, `docs/OPERATIONS_RUNBOOK.md`.
- [ ] **2. Define benchmark and quality corpus.** Select representative PDF/OCR books and fixed model/prompt versions; record expected output and a human review rubric. **Accept:** corpus manifest, privacy handling, thresholds for throughput, latency, failures, and quality. **Verify:** two runs use identical inputs/config. **Depends:** 1. **Likely files:** `tests/fixtures/`, `docs/benchmark.md`.
- [ ] **3. Add missing module tests.** Cover file validation, state transitions, chunk idempotency/fencing, stage replay, retention protection, and auth boundary where current tests are thin. **Accept:** deterministic tests for both success and failure edges, no live dependency. **Verify:** focused tests plus existing suite pass. **Depends:** 1. **Likely files:** `tests/test_ops.py`, `tests/test_workflow.py`, new focused test modules.

### Checkpoint A
- [ ] Test suite green; deployed path identified; no files deleted.

## Phase 2 — full-stack evidence

- [ ] **4. Add controlled integration environment.** Start PostgreSQL, Temporal, MinIO, API and workers with deterministic fake Chunker/SFT/model endpoints. **Accept:** one PDF and one OCR JSON complete through status/events/download; isolated data and no real model calls. **Verify:** CI integration command and repeatable local Compose run. **Depends:** 2, 3. **Likely files:** `compose.task2.yml` or a test override, `tests/integration/`, CI workflow.
- [ ] **5. Add crash/control integration cases.** Kill a stage worker, retry, pause, resume, cancel, and deliver duplicate/late results. **Accept:** one terminal job state, no duplicate published artifact, valid checkpoint recovery, correct command results. **Verify:** automated integration suite with actual Temporal/PostgreSQL/S3-compatible services. **Depends:** 4. **Likely files:** `tests/integration/`.
- [ ] **6. Capture per-stage measurements.** Use existing stage snapshots/timing data and add only missing timestamps for queue wait and wall time. **Accept:** machine-readable per-book/per-stage records with configuration and service versions; no prompt/output bodies in metrics. **Verify:** controlled run reconciles stage totals to observed book wall time within documented overlap/wait semantics. **Depends:** 4. **Likely files:** `backend/ops/analytics.py`, `backend/ops/runtime.py`, benchmark tool.
- [ ] **7. Run throughput baseline and tuning experiment.** Measure OCR, Chunker, SFT, review, publish, and downstream model queues; change one limit per experiment. **Accept:** p50/p95 stage wait/runtime, books/hour, errors/retries, CPU/RAM, and comparison table with repeat runs. **Verify:** same corpus/config; retain only changes that improve agreed goals without quality regression. **Depends:** 2, 5, 6. **Likely files:** `tools/task2/`, `docs/benchmark.md`, relevant config after evidence.

### Checkpoint B
- [ ] Full-stack pass, restart pass, and reproducible baseline; bottleneck named from measurements.

## Phase 3 — simplify and set service ownership

- [ ] **8. Decide the async broker boundary.** Document whether Temporal remains the sole job scheduler and whether a separate broker is needed for fan-out domain events. **Accept:** one owner per job, event schema/consumer/delivery policy if broker approved, explicit rejection of dual scheduling. **Verify:** architecture review against cancellation, replay, retries, idempotency, and recovery cases. **Depends:** 5, 7. **Likely files:** `docs/ARCHITECTURE_DECISIONS.md`.
- [ ] **9. Rationalize source and deployment files.** Inventory callers/imports and deployed references; remove only unused legacy paths, duplicate Dockerfiles/Compose overlays, stale docs and dead config. **Accept:** smaller documented entry-point set, unchanged API/output behavior, rollback image still available. **Verify:** unit/integration suites, image builds, Compose validation and legacy read/download sample. **Depends:** 1, 5, 8. **Likely files:** `backend/`, Dockerfiles, Compose files, docs; split into small PRs by boundary.
- [ ] **10. Implement broker event slice only if Task 8 approves it.** Publish one named event from committed state via outbox; add one idempotent consumer and dead-letter/replay procedure. **Accept:** duplicate delivery safe, no book-stage scheduling in broker, event observed end to end. **Verify:** integration test with broker outage/recovery. **Depends:** 8. **Likely files:** `backend/ops/outbox.py`, new event module, Compose test config. **Skip entirely** if no separate event use case exists.

### Checkpoint C
- [ ] One documented execution architecture; all live paths and recovery procedures still work.

## Phase 4 — CI/CD and quality release gates

- [ ] **11. Add CI gates.** On pull requests run lint/syntax, module/contract tests, image build, Compose validation; on `dev` run full-stack integration and quality smoke tests. **Accept:** failures block promotion and logs/artifacts identify failed stage. **Verify:** intentional failing test blocks pipeline. **Depends:** 4, 5. **Likely files:** `.github/workflows/` or chosen CI system.
- [ ] **12. Create isolated dev and production delivery.** Create/protect `dev`; promote the same immutable image digest from staging to `main` production, with additive migrations, health/rollback checks, separate secrets/DB/bucket/Temporal namespace. **Accept:** staging auto-deploy on `dev`, production deploy on `main` only after review/gates, backup and rollback rehearsed. **Verify:** staging deployment and rollback drill; production deploy only after final review. **Depends:** 1, 11. **Likely files:** CI/CD workflow, deployment manifests, runbook.
- [ ] **13. Add whole-output quality suite.** Validate schema, source citations/grounding, duplicate pairs, rejection distribution, selected-pair count, and human-rated relevance/correctness on fixed corpus. **Accept:** thresholds established before optimization; CI smoke gate plus periodic larger human review; results versioned with model/prompt/config. **Verify:** deliberately degraded fixture fails the gate, stable baseline passes. **Depends:** 2, 4, 7. **Likely files:** `tests/quality/`, evaluation tool, rubric/corpus manifest.

### Final checkpoint
- [ ] All fast and integration tests pass; throughput and quality meet agreed targets; staging and rollback are proven; production cutover has a named job owner and documented recovery path.
