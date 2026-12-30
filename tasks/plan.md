# Plan: simplify Book2SFT and establish measured delivery

## Current baseline (source inspection, 2026-12-17)

- The legacy `backend/main.py` runs an in-process book queue. The operations path uses PostgreSQL, Temporal task queues, MinIO, and an adapter that reuses legacy processing methods. These are two execution paths, not yet two independent implementations of generation.
- `compose.task2.yml` already runs API, worker, cleanup, LLM gateway, Temporal, PostgreSQL, MinIO, and SFT services. There are three Dockerfiles and several Compose overlays. Do not remove any until deployed entry points and in-flight jobs are known.
- Four `tests/` modules exist. Most tests are contracts/mocks; the native Temporal/PostgreSQL/S3 test is conditional. There is no `.github/workflows` directory or `dev` branch in this checkout.
- Stage and chunk timings exist, but no production workload measurements were available here. No bottleneck or safe concurrency target can yet be claimed.
- The working tree has unrelated untracked `.idea/` and `reports/`; this plan leaves them untouched.

## Target architecture

Client -> operations API -> PostgreSQL command/outbox -> Temporal book workflow -> separate OCR, Chunker, SFT, review, and publish activity queues -> object storage. The existing LLM gateway remains the shared admission point for model calls. PostgreSQL stores commands, checkpoints, and audit; object storage holds large inputs/outputs. Run API, workflow workers, cleanup, gateway, and external Chunker/SFT services as independently deployable processes/images only where separate scaling or ownership is useful.

**Broker decision gate:** Temporal already supplies durable async task queues. Do not add a second broker to schedule book stages. If requirements call for independent fan-out events (for example notifications or analytics consumers), specify those events and delivery guarantees, then add a broker through a transactional outbox. If the requirement is to replace Temporal with RabbitMQ/Kafka, first produce a separate migration design covering replay, long-running work, retries, cancellation, ordering, idempotency, and in-flight workflows. Exactly one system must own each job.

## Sequence and release gates

1. Inventory deployments and data before deleting files. Identify the live entry point, active jobs, volumes, secrets, and consumers of legacy endpoints.
2. Add reliable module/contract and full-stack tests. Establish a controlled fixture set and a repeatable baseline for stage time, queue wait, throughput, resource use, and output quality.
3. Profile the baseline, change one concurrency constraint at a time, and rerun the same corpus. Include downstream Chunker/SFT/model capacity; higher worker counts alone may reduce throughput.
4. Clean legacy code and deployment files only after the new path passes parity, recovery, and rollback tests and old jobs are drained or explicitly migrated.
5. Establish CI/CD: `dev` deploys to isolated staging after checks; `main` deploys the same immutable image digest to production after staging evidence and an explicit production gate. Run additive migrations before traffic switch. Preserve rollback image and backups.
6. Add a message broker only if the decision gate identifies a concrete event use case that Temporal cannot serve cleanly.

## Acceptance criteria

- One documented owner for each new and historical job; no duplicate execution during cutover.
- Unit/contract, integration, recovery, and quality tests run in CI with an explicit small fast suite and a slower real-service suite.
- Benchmark outputs per-stage queue wait and execution duration, p50/p95, books/hour, failures/retries, CPU/RAM, model saturation, and corpus/versions/config; the same workload is used for before/after comparisons.
- Quality gate compares selected pairs against a fixed human-reviewed corpus using schema validity, source grounding, duplicate rate, rejection reasons, and blinded sample review; thresholds are agreed before tuning.
- `dev` and `main` deploy to distinct environments with no shared database, bucket, secrets, or Temporal namespace. Production uses an immutable image promoted from staging, health checks, database/object backups, and rehearsed rollback.
- Obsolete Docker/Compose files are removed only when no deployed path or recovery procedure refers to them.

## Risks and decisions

| Risk | Mitigation |
| --- | --- |
| Two job owners during migration | Freeze legacy intake, drain/import terminal history, verify IDs and outputs, then switch traffic. |
| More workers overload model/Chunker | Measure downstream queues and error rate; increase one limit at a time. |
| Mock tests pass while integration fails | Real-service staging test with controlled OCR/SFT responses and restart scenarios. |
| Quality drops while throughput rises | Fixed corpus, versioned prompts/models, blinded review and quality thresholds. |
| Deployment destroys data or blocks rollback | Additive migrations, backup/restore rehearsal, immutable digest, no automatic volume deletion. |
| Second broker duplicates Temporal | Broker decision gate and single job owner. |
| Current local admin mode reaches production | Replace/guard `OPS_TRUSTED_LOCAL_MODE` with the intended production authentication before exposure. |

## Open inputs before implementation

- Exact current server entry point and access to staging/prod configuration (without copying secrets into the repo).
- Representative books, expected quality rubric, and acceptable throughput/latency/failure targets.
- Deployment platform and registry; branch protection/review rules; whether production promotion should be manual or automatic after gates.
- Whether “message broker” means book-stage scheduling or separate domain events.

Task details and verification are in [todo.md](todo.md). No deployment, branch creation, destructive cleanup, or service changes are part of this planning step.
