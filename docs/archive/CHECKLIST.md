# RabbitMQ migration master checklist

- [ ] **unverified (real book through SFT)** A one-page disposable test reached
  completed OCR and Chunker, then failed on a stale SFT model ID. The ignored
  SFT env was corrected and workers recreated; a post-correction book run is
  pending because the local test proxy stopped. Evidence:
  `reports/migration/user-book-failure-2026-12-21.md`.

- [x] **done (disposable full-stack startup)** Following the ops-api path fix,
  all application and infra containers became healthy; frontend `/health`,
  `/ready`, and `/v1/ops/jobs` returned 200. Evidence:
  `reports/acceptance/full-stack-smoke.txt`; commit `9ffd8fc`.
  Real-book and deployed parity remain unverified.

- [ ] **unverified (root test env model access)** The newly prepared ignored
  root `.env` passed a listed-model check and one-token chat through the
  test-only SOCKS5 proxy. Evidence:
  `reports/acceptance/root-env-model-probe.txt` and
  `reports/acceptance/pytest-after-root-model-env.txt` (88 passed, 1 skipped).
  The caller-mediated path and full-book acceptance remain unverified.

- [ ] **unverified (test-only model access)** Ignored backup metadata GET and
  explicit one-token chat through the user-specified SOCKS5 test proxy both
  returned HTTP 200; the configured backup model name is stale (404).
  Evidence: `reports/acceptance/model-proxy-probe.txt` and
  `reports/acceptance/pytest-light-model.txt` (88 passed, 1 skipped).
  Caller-mediated and real-book behavior remain unverified.

Rule: mark an item complete only with a passing evidence path and commit hash. `PHASE_REPORT.md` records the active gate. Independent later-phase work may proceed, but cutover and retirement require their earlier acceptance gates.

The original phases 0–7 are mapped to current evidence and open gates in `PHASE_STATUS_FA.md`. This checklist's phase 8 is the original phase 7 hardening work, separated from legacy retirement for tracking.

## Phase 0 — baseline

- [ ] **blocked** Complete repository and deployed inventory — source draft: `INVENTORY.md`, `reports/phase0/routes.txt`; deployed cron/systemd unknown; evidence commit `bb025b8` for route output.
- [x] **done (infrastructure skip explicitly accepted)** Existing local suite — `reports/phase0/pytest-pinned-external.txt`: 36 passed, 1 skipped; `reports/phase0/unittest-pinned-external.txt`: 37 run, 1 skipped; evidence commit `f1f8e13`; external pin `4b7f410`. Native case remains unverified.
- [x] **done (local ops baseline)** HTTP/SSE/download golden capture and baseline file — `reports/phase0/golden-verify.txt`, `tools/golden/baseline.json`; commit `bb025b8`. Live-stack replay remains unverified.
- [ ] **unverified** Missing section 38 scenarios automated on current code — guard tests and mutations in `reports/phase0/mutation-results.txt`, commit `bb025b8`; real worker interruption and migration parity remain.
- [x] **done (local baseline)** Black check, schema dump, baseline tag — `reports/migration/black-check.txt`, `reports/migration/pytest-after-black.txt`, `reports/migration/golden-after-black.txt`; format commit `d9e12a0`; `baseline-pre-refactor` points to `887bf258`.

## Phase 1 — layout

- [x] **done (ops-api extraction)** Operations API and persistence modules
  moved to `services/ops-api/src/ops_api/`; only legacy execution modules
  remain in `backend/ops/`. Six HTTP endpoint tests and the local golden pass:
  `reports/phase1/{pytest-ops-move,golden-ops-move,image-ops-move}.txt`;
  commit `ed1d44a`. This closes the requested extraction slice; full
  production behavior parity still needs a deployed stack check.

- [ ] **unverified (new LLM Caller slice)** Model requests from embedded OCR,
  Chunker and SFT route through RabbitMQ and a separate caller; local tests:
  `reports/migration/pytest-llm-caller.txt` (76 passed, 1 skipped), local golden
  match, disposable caller/worker startup. Real model response and full-book
  behavior remain unverified; implementation commits `195133e`, `eb3390b`;
  rebuilt caller and quorum retry queue: `reports/migration/llm-retry-stack.txt`.

- [ ] Move services with identical behavior; full tests and golden exact match; separate `[P1]` commits — pending.

## Phase 2 — contracts

- [ ] **unverified (real-book tooling prepared)** One-book acceptance and
  three-book shadow scripts have passing dry-runs in
  `reports/acceptance/{real-book-dry-run,shadow-dry-run}.txt`; offline suite:
  `reports/acceptance/pytest-offline-tools.txt` (85 passed, 1 skipped).
  Real PDFs and model output remain pending; commit `2ba2f67`.

- [ ] Versioned messages, no cross-service imports, CI contract/golden tests — pending.

## Phase 3 — container and environment

- [x] **done (requested local Docker/infra gate)** All 11 service images built;
  PostgreSQL, RabbitMQ and MinIO became healthy; real env files remain
  untracked. Evidence: `reports/phase2/{compose-all-build,infra-up,audit}.txt`;
  commit `b123257`. Deployed stack parity is still unverified.

- [x] **done (disposable embedded startup)** OCR, Chunker, SFT, Review, Tracker, compatibility API, Web Edge, and Frontend images built and started; `reports/migration/{ocr-build,embedded-worker-build,tracker-build,embedded-services-up}.txt`; commits `288131d`, `967218f`, `a688541`, `a784492`, `d082cd5`. Real LLM processing remains unverified.
- [x] **done (empty database schema boot)** Operations migration then Tracker migration created required tables on a disposable empty PostgreSQL database; `reports/migration/empty-db-migration.txt`; commit `288131d`.
- [x] **done (Tracker migration ledger)** Transaction lock, applied filename/hash check and repeat run passed on disposable PostgreSQL; `reports/migration/{tracker-ledger-live,pytest-tracker-ledger}.txt`.

- [ ] Service Dockerfiles, Compose, scoped env, successful stack golden comparison — pending.
- [x] **done (local Compose build/start)** Nine application images built; all application containers, migration job and frontend started with disposable env files; `reports/migration/{compose-app-build,compose-full-up}.txt`. Real legacy API and external AI traffic were not tested in this Compose check.
- [x] **done (runtime image env audit)** Ten local application images contained no service env file under their runtime app path and no secret-named image environment variable; `reports/migration/image-env-audit.txt`. Historical Git objects and all image layer bytes are outside this check.
- [x] **done (operations API bearer auth slice)** Login, Bearer session, logout and one-time admin bootstrap passed local tests; `/ops/` static assets served in the disposable stack. `reports/migration/{pytest-auth,auth-stack-smoke}.txt`. Main monitoring UI login and production ingress remain open.
- [x] **done (infra only)** Isolated PostgreSQL/RabbitMQ/MinIO Compose started and probed — `reports/migration/{rabbit,minio,postgres}-live.txt`; commit `2da5243` for initial probes. Application images remain pending.

## Phase 4 — shadow tracker

- [x] **done (public embedded OCR slice)** PDF upload reached OCR completed through the new Compose stack; subsequent cancel settled and fenced pending Chunker work; `reports/migration/embedded-ocr-live.txt`; commit `1361e62`. Scanned-page vision and downstream real model stages remain unverified.

- [ ] RabbitMQ relay, tracker tests, three full-book shadow comparisons without mismatch — pending.
- [x] **done (local pipeline slice)** OCR → Chunker → two SFT chunks → Review task on disposable RabbitMQ/PostgreSQL/MinIO stack; `reports/migration/{ocr-to-chunker,chunker-to-sft,sft-to-review,sft-two-chunk}-live.txt`; commits `c55efd2`, `801a3ec`, `989573b`, `73b8e93`. Shadow comparison and Review execution remain unverified.
- [x] **done (local synthetic completion)** Supplied OCR JSON → Chunker → two SFT chunks → book selection and Review PDF → Publish → completed job; `reports/migration/{review-to-publish,publish-complete}-live.txt`; commits `173ac7a`, `e54ce2a`. Real AI parity and shadow comparison remain unverified.
- [x] **done (full local synthetic path and lease recovery)** PDF → OCR → Chunker → two SFT chunks → Review PDF → Publish → completed; expired stage and chunk claims republished; `reports/migration/{pdf-to-publish,lease-sweeper}-live.txt`; commits `877feec`, `8ad3450`. Real book and chaos gates remain unverified.

## Phase 5 — flagged cutover

- [ ] **unverified (real model acceptance ready)** `tools/migration/live_llm_e2e.py` checks one or more real PDFs after service env files are filled; implementation/test commit `691a5d6`, suite evidence `reports/migration/pytest-live-script.txt`. No real model result or ten distinct successful books yet.

- [ ] One owner per job, queue workers, ten successful books, section 38 and load checks — pending.
- [x] **done (synthetic repeatability only)** Ten sequential PDF jobs on Compose reached completed; `reports/migration/ten-pdf-jobs-live.txt`. The real-book cutover criterion remains unverified.
- [x] **done (ownership slice)** `OPS_ENGINE` is stored per job in the create transaction; Temporal outbox ignores Rabbit jobs; `reports/migration/owner-migration-live.txt`, `reports/migration/command-live.txt`, commit `4ee3bc7` and `25f6d4a`.

## Phase 6 — Temporal retirement

- [ ] Remove live Temporal path; regression and golden green — pending.

## Phase 7 — legacy retirement

- [ ] Drain, reconcile counts/checksums, single entry point, frontend compatibility — pending.

## Phase 8 — hardening

- [ ] **unverified (remote CI)** Workflow added in `.github/workflows/ci.yml`; local suite and all image builds passed in `reports/migration/{pytest-ci-local,ci-local-build}.txt`; commit `6f974c6`. Remote CI run has not been observed.

- [x] **done (disposable metadata backup/restore)** Rabbit-owned job and binary outbox restored into an empty PostgreSQL database with checksum validation; `reports/migration/backup-restore-live.txt`; commit `234cbb4`. Object-store backup/restore remains unverified.
- [x] **done (disposable object and broker drills)** A new test object survived export, bucket recreation and SHA-256 checked restore; one quorum message survived RabbitMQ restart. `reports/migration/{minio-restore-drill,rabbit-restart-drill}.txt`. Active-job chaos and full object-store recovery remain unverified.

- [ ] Chaos, retention, backup/restore, CI, docs and final Definition of Done — pending.
