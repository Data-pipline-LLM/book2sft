# Embedded processing sources

The OCR, Chunker, and SFT queue workers no longer call external OCR, Chunker,
or SFT HTTP services. Tracker remains the claim and result authority.

- OCR: PyMuPDF extracts PDF text blocks. Pages without embedded text are rendered
  and sent to the configured vision-capable LLM endpoint. The output follows the
  supplied Chunker input shape: `pages[].blocks[].{category,text}`. The supplied
  OCR implementation was only an HTTP call to `/ocr/pdf`; exact model parity is
  unverified.
- Chunker: `services/chunker-worker/src/chunker_worker/source_v14.py` is an
  unchanged copy of `external_codes/Chunker_Book/src/persian_ocr_chunker_full_llm_v14.py`
  (SHA-256 `3207c54f8e9ccc649b42f1073981bf006918aaa0daa7b53a29541f8ac876bb86`).
  The worker runs it on a temporary OCR book folder and uploads `chunks.jsonl`.
  The worker sends chat requests through its local RabbitMQ bridge.
- SFT: `services/sft-worker/src/sft_worker/vendor/` contains the supplied
  instruction assessment, generation, evaluation, and orchestrator policy.
  A local dispatcher calls these functions in process. Their model clients use
  the local bridge and `VLLM_MODEL_NAME`; `USE_MOCK_MODEL=0` is mandatory.
  Review embeds the supplied book-level selection function locally.

## Model request transport

OCR, Chunker and SFT use a loopback OpenAI-compatible facade supplied by
`packages/contracts/llm_bridge.py`. The facade publishes durable requests to
`q.llm.requests` and awaits a response on each worker's durable reply queue.
`llm-caller` alone sends HTTP to the configured model endpoint. It admits
requests under an adaptive concurrency window, puts failed requests on lower
priority local queues backed by a separate durable `q.llm.retry` queue, and
tries transient errors up to five times. The primary and retry queues have
separate RabbitMQ channels, so waiting retries cannot exhaust the primary
queue's prefetch allowance. Its
confirmed response publish precedes acknowledgement of the request. A caller
restart requeues unacknowledged requests, which may repeat an upstream call;
model operations must tolerate at-least-once delivery. This transport has
unit tests with a mocked HTTP client; no real LLM connection was tested.

The compatibility operations API now runs inside Compose. `ops-migrate` creates
the operational schema before Tracker's additive migration; `storage-init`
creates the dedicated object bucket. The public edge proxies to `ops-api`.

Evidence: `reports/migration/empty-db-migration.txt`,
`reports/migration/embedded-stack-smoke.txt`, and
`reports/migration/pytest-embedded.txt`. These checks do not prove OCR quality
or real LLM output parity.

`reports/migration/backup-restore-live.txt` verifies metadata backup/restore
including Rabbit outbox bytes. MinIO object bytes need a separate backup.

`reports/migration/embedded-ocr-live.txt` verifies the public upload through
the embedded OCR stage and cancellation fencing on the disposable Compose stack.

## Real model acceptance script

Fill the gitignored `deploy/env/*.env` files from their examples. Set the OCR
model to one that accepts image input. The first command checks configuration
without contacting the LLM or the stack:

```bash
python -m tools.migration.live_llm_e2e
```

Start the Compose stack with those files, then use a representative PDF that
should produce at least one accepted training pair:

```bash
python -m tools.migration.live_llm_e2e --pdf /path/to/book.pdf --base-url http://127.0.0.1:8080
```

For the ten-book gate, list ten distinct PDF paths after `--pdf`.

The script submits through the public edge, waits for completion, checks all
five stages and every SFT chunk, then downloads the selected SFT dataset and
verifies its checksum. It prints the job ID for follow-up if it times out. It
does not cancel a timed-out job.
