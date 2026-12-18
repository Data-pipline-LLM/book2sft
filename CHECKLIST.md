# RabbitMQ migration master checklist

Rule: mark an item complete only with a passing evidence path and commit hash. `PHASE_REPORT.md` records the active gate. No later phase begins while the preceding gate is open.

## Phase 0 — baseline

- [ ] **blocked** Complete repository and deployed inventory — source draft: `INVENTORY.md`, `reports/phase0/routes.txt`; deployed cron/systemd unknown; evidence commit `bb025b8` for route output.
- [ ] **blocked** Existing full test suite green — supplied external checkout: `reports/phase0/pytest-recheck.txt` has 35 passed, 1 failed, 1 skipped. Isolated compatible revision: `reports/phase0/pytest-compatible-external.txt` has 36 passed, 1 skipped at Book2SFT `f59607c` and external `4b7f410`. Native case remains unverified.
- [x] **done (local ops baseline)** HTTP/SSE/download golden capture and baseline file — `reports/phase0/golden-verify.txt`, `tools/golden/baseline.json`; commit `bb025b8`. Live-stack replay remains unverified.
- [ ] **unverified** Missing section 38 scenarios automated on current code — guard tests and mutations in `reports/phase0/mutation-results.txt`, commit `bb025b8`; real worker interruption and migration parity remain.
- [ ] **blocked** Lint/format, schema dump, baseline tag — schema in `reports/phase0/schema.sql`, commit `bb025b8`; Black fails on existing files in `reports/phase0/black-recheck.txt` at `cf4175b`; no tag until gate green.

## Phase 1 — layout

- [ ] Move services with identical behavior; full tests and golden exact match; separate `[P1]` commits — pending.

## Phase 2 — contracts

- [ ] Versioned messages, no cross-service imports, CI contract/golden tests — pending.

## Phase 3 — container and environment

- [ ] Service Dockerfiles, Compose, scoped env, successful stack golden comparison — pending.

## Phase 4 — shadow tracker

- [ ] RabbitMQ relay, tracker tests, three full-book shadow comparisons without mismatch — pending.

## Phase 5 — flagged cutover

- [ ] One owner per job, queue workers, ten successful books, section 38 and load checks — pending.

## Phase 6 — Temporal retirement

- [ ] Remove live Temporal path; regression and golden green — pending.

## Phase 7 — legacy retirement

- [ ] Drain, reconcile counts/checksums, single entry point, frontend compatibility — pending.

## Phase 8 — hardening

- [ ] Chaos, retention, backup/restore, CI, docs and final Definition of Done — pending.
