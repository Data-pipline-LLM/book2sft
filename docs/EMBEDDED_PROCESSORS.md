# Processing sources

The OCR worker calls the external OCR HTTP service. Chunker and SFT run their
supplied processing code in their own queue workers. Tracker remains the claim
and result authority.

- OCR: `POST /ocr/pdf` with Bearer authentication follows `OCR_SERVICE.md`. The
  adapter converts `pages[].cells[]` into the Chunker input shape
  `pages[].blocks[]`. `OCR_PROXY_URL` is optional for local tests; production
  sends requests directly.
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

Chunker and SFT use a loopback OpenAI-compatible facade supplied by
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
creates the dedicated object bucket. The frontend proxies directly to `ops-api`.

Evidence: `reports/migration/empty-db-migration.txt`,
`reports/migration/embedded-stack-smoke.txt`, and
`reports/migration/pytest-embedded.txt`. These checks do not prove OCR quality
or real LLM output parity.

`reports/migration/backup-restore-live.txt` verifies metadata backup/restore
including Rabbit outbox bytes. MinIO object bytes need a separate backup.

`reports/migration/embedded-ocr-live.txt` records an earlier embedded OCR test;
the current external adapter was checked with a one-page scanned PDF.

## Real model acceptance script

Fill the gitignored `deploy/env/*.env` files from their examples. Configure
`OCR_ADDRESS` and `OCR_API_KEY`. The first command checks configuration
without contacting the LLM or the stack:

```bash
python -m tools.migration.live_llm_e2e
```

Start the Compose stack with those files, then use a representative PDF that
should produce at least one accepted training pair:

```bash
python -m tools.migration.live_llm_e2e --pdf /path/to/book.pdf --base-url http://127.0.0.1:18080
```

For the ten-book gate, list ten distinct PDF paths after `--pdf`.

The script submits through the public edge, waits for completion, checks all
five stages and every SFT chunk, then downloads the selected SFT dataset and
verifies its checksum. It prints the job ID for follow-up if it times out. It
does not cancel a timed-out job.
