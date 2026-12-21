# Testing the Rabbit pipeline

## Before model configuration

The following commands only print a plan. They do not read model credentials,
submit jobs or contact the LLM:

```bash
python tools/acceptance/real_book_runner.py \
  --pdf tests/fixtures/sample.pdf --env deploy/env/ocr-worker.env --dry-run
python tools/shadow/shadow_compare.py \
  --pdfs book1.pdf book2.pdf book3.pdf \
  --env deploy/env/ocr-worker.env --dry-run
```

Run the local unit/contract suite and golden capture separately:

```bash
python -m pytest -q services/ops-api/tests services/tracker/tests \
  services/ocr-worker/tests services/chunker-worker/tests \
  services/sft-worker/tests services/review/tests services/publish/tests \
  services/web-edge/tests services/llm-caller/tests tests
python -m tools.golden.capture
```

## Model configuration

A light connectivity probe can use the ignored model backup without copying
its key into service env files. The proxy is passed only to this test command:

```bash
python tools/acceptance/model_connection_probe.py \
  --env external_codes/Data-construction-pipeline/.env.bak_model_20260622_093534 \
  --proxy socks5h://localhost:1080
```

The default probe performs only `GET /v1/models` and reports the HTTP status
and whether the configured model is listed. An optional bounded chat probe
uses one output token:

```bash
python tools/acceptance/model_connection_probe.py \
  --env external_codes/Data-construction-pipeline/.env.bak_model_20260622_093534 \
  --proxy socks5h://localhost:1080 --chat --use-listed-model
```

The listed-model flag is **test only**: it chooses an advertised model when
the backup's configured name is stale. The observed backup model was not
listed; a direct one-token call with that name returned 404, while the
explicit listed-model call returned 200. The probe prints no key, model name
or response body and does not configure a proxy for production. Evidence is
in `reports/acceptance/model-proxy-probe.txt`.

Each worker needs its model name (`OCR_LLM_MODEL`, `CHUNKER_LLM_MODEL`,
`VLLM_MODEL_NAME`). The upstream URL and optional key belong only in
`deploy/env/llm-caller.env`: use a shared `LLM_BASE_URL`, or set all three
`LLM_OCR_BASE_URL`, `LLM_CHUNKER_BASE_URL`, `LLM_SFT_BASE_URL` values.
Per-profile keys are `LLM_OCR_API_KEY`, `LLM_CHUNKER_API_KEY`, and
`LLM_SFT_API_KEY`; `LLM_API_KEY` is a shared fallback. The older
`OCR_LLM_URL` and `SFT_LLM_URL` names do not configure upstream calls in
the Rabbit workers. Keep real env files under `deploy/env/`; Git ignores them.

`python -m tools.migration.live_llm_e2e` checks env consistency without
connecting to a model. A missing value causes the runner scripts to print
`SKIP` and exit without submitting a job.

## After model configuration

Start the stack and run one representative book:

```bash
docker compose --env-file deploy/env/infra.env \
  -f deploy/compose.infra.yml -f deploy/compose.yml up -d --wait
python tools/acceptance/real_book_runner.py \
  --pdf /path/to/representative-book.pdf --env deploy/env/ocr-worker.env \
  --base-url http://127.0.0.1:8080
```

The runner reports the job ID, elapsed time, each stage's elapsed time,
dataset SHA-256, chunk count and selected SFT pair count. It verifies the
download checksum against the API header. To exercise ten books, run it
once for each of ten distinct PDFs and retain every JSON result.

For shadow comparison, start separate legacy Temporal and Rabbit stacks, then
provide both API URLs. The runner reads every PDF in the folder:

```bash
python tools/shadow/shadow_compare.py \
  --books-dir tests/fixtures/books \
  --env deploy/env/ocr-worker.env \
  --legacy-url http://127.0.0.1:8088 \
  --rabbit-url http://127.0.0.1:18080
```

The table includes both checksums and old/new chunk and pair counts. The
acceptance threshold is strictly below 5% for both counts on every book.
Checksums are reported as an exact-equality signal; model output can vary
between runs, so a differing digest needs review but is not converted into
a percentage. Both stacks must provide compatible operations API routes.
The book and shadow commands have only been exercised in dry-run and mocked
tests; no real-book acceptance has been run yet.

## Local processing capacity

The disposable Compose stack runs one container per worker type with two OCR,
two Chunker and six SFT child processes. Each process has its own durable
outbox file and LLM reply identity. Set `OCR_PROCESSES`,
`CHUNKER_PROCESSES` and `SFT_PROCESSES` in their ignored
`deploy/env/<service>.env` files; the tracked `.env.example` files show defaults. The
LLM Caller starts at `LLM_CALLER_INITIAL_CONCURRENCY` (default 4), grows by
one slot per successful response below its congestion threshold (roughly
doubling after one full window of successes), then grows linearly after an
upstream 429 or 503 halves the window and sets the threshold. Its ceiling
is `LLM_CALLER_MAX_CONCURRENCY` in the ignored
`deploy/env/llm-caller.env`; changing it requires recreating `llm-caller`.
Connection failures such as 502 remain retryable without being treated as
proof that the model's concurrency limit was exceeded. Check
`/v1/ops/services` for queue consumer counts and `/v1/ops/live-llm` for the
current Caller window and queue before raising the ceiling further.
