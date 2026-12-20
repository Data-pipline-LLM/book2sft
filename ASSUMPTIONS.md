# Assumptions

- 2026-12-20: The timestamped `.env.bak_model_20260622_093534` under the ignored external checkout is the model env file the user referred to. It is read only for lightweight tests. The SOCKS5 proxy is a test CLI argument, not a production setting; no credential is copied into tracked files or service images.
- The backup's configured model name is stale. Selecting the first model advertised by `/v1/models` is allowed only with an explicit one-token test flag; it does not rewrite worker or caller env files.

- 2026-12-20: `backend/ops/` retains only Temporal and compatibility execution modules until the requested post-acceptance retirement. The API and persistence modules have one source of truth under `services/ops-api/src/ops_api/`; the root `ops_api` symlink exposes that package to local tests and migration tools without copying code. Linux Docker images copy the service source directly.

- 2026-12-20: For the shadow gate, the requested <5% threshold applies to chunk and selected-pair counts. SHA-256 digests are shown with exact equality because a checksum has no meaningful percentage difference. A differing digest is reported for review; stochastic model output may differ even when counts pass.
- The new acceptance scripts reuse the existing end-to-end checker. `--dry-run` prints a plan without requiring PDFs or env files. A live run requires valid service env and available APIs; no network/model check is performed before the user fills env.

- 2026-12-20: The latest request supersedes direct model calls from OCR, Chunker and SFT. Their embedded processors retain their OpenAI-compatible local call shape, but a loopback bridge publishes each request to RabbitMQ. Only `llm-caller` knows the external model URL and key. Each worker uses a persistent private `q.llm.responses.<worker-id>` queue so competing workers cannot consume one another's replies.
- The five-attempt limit counts the first model call. Each transient failure demotes the request to a lower local feedback level and delays its retry, leaving fresh work eligible. AIMD grows the concurrency window after successful calls and halves it on overload. The caller cannot discover an exact upstream limit without live observations.
- Transient model failures are confirmed into the separate durable `q.llm.retry` queue before the prior delivery is acknowledged. The caller consumes this queue on a separate RabbitMQ channel so failed work cannot exhaust the primary queue's prefetch allowance. Retry priority remains in the caller's local feedback queue.
- The user deferred real LLM connection tests. A placeholder caller URL is sufficient for local container health checks; it is not evidence that model processing works. Existing Temporal and compatibility paths remain until real-book and migration gates pass.

- 2026-12-19 user direction supersedes the earlier HTTP-adapter rule: OCR, Chunker, and SFT processing must run inside their respective queue workers. The supplied OCR path is an HTTP call to a separate OCR service, with no OCR model code in `external_codes`; local PDF text extraction and vision LLM transcription are used for that stage. Scanned-page quality must be measured against the former OCR service before parity can be claimed.
- The operations API is kept as an isolated compatibility service in Compose while the public API is migrated. Its local trusted mode is enabled only in disposable test env files; the example remains disabled. Bearer authentication is now connected to the operations console; TLS and deployed ingress still require validation.

- The new Compose stack runs the compatibility operations API as `ops-api`;
  real configuration for each service lives in its ignored
  `deploy/env/<service>.env` file. The legacy runtime remains available for
  existing Temporal jobs until cutover is verified.

- Phase 0 uses the currently checked out ops API as the behavior baseline because no isolated staging stack is available yet. The local ASGI golden is valid for those routes only; production and legacy parity remain unverified.
- The three tracked `.env.staging.*` snapshots are local operational data. Removing them from Git index while retaining local files is the least destructive way to stop future tracking. Existing Git history still needs credential rotation and an owner-reviewed history cleanup if required.
- The sibling `Data-construction-pipeline` checkout is present but at a revision lacking `services/ops_control.py`; commit `4b7f410` on `origin/feature/pipeline-edits` contains it. The failing test remains enabled. No external checkout or contract is changed without a confirmed compatible pin.
- Black's current default format would rewrite 39 existing files. Phase 0 records the baseline failure and defers bulk formatting to a separately reviewed change because a large formatting diff would obscure behavior comparison.
