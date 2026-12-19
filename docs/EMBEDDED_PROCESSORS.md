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
  `CHUNKER_LLM_URL` is the OpenAI-compatible chat-completions endpoint.
- SFT: `services/sft-worker/src/sft_worker/vendor/` contains the supplied
  instruction assessment, generation, evaluation, and orchestrator policy.
  A local dispatcher calls these functions in process. Their model clients use
  `VLLM_BASE_URL` and `VLLM_MODEL_NAME`; `USE_MOCK_MODEL=0` is mandatory.
  Review embeds the supplied book-level selection function locally.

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
