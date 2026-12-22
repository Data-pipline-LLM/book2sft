# Standalone book tests

These scripts run without an agent. They need Python 3 and `curl`; install `tqdm` with `python3 -m pip install tqdm` for live progress bars. Without it, stage changes are printed as text. `check_results.py --chart` optionally uses matplotlib. Put PDFs in `tests/fixtures/books/` and start the Book2SFT stack first. The default API is `http://localhost:18080`. For an authenticated API, set `OPS_API_TOKEN` in your shell. The token is not written to result files. When the disposable caller env uses a host SOCKS proxy, the runners additionally need Docker and `socat`.

For the disposable stack, values in the root `.env` are **not automatically passed** to worker containers. Set `OCR_ADDRESS` and `OCR_API_KEY` in ignored `deploy/env/ocr-worker.env`; the OCR worker calls the external `/ocr/pdf` API. Copy `VLLM_BASE_URL` and `VLLM_API_KEY` to `LLM_BASE_URL` and `LLM_API_KEY` in `deploy/env/llm-caller.env`; copy the model name to `CHUNKER_LLM_MODEL` in `chunker-worker.env` and `VLLM_MODEL_NAME` in `sft-worker.env`. Recreate those containers after changing env files. Only Chunker and SFT use RabbitMQ to reach `llm-caller`. Set `OCR_PROXY_URL` in the ignored OCR env for local proxy tests; leave it unset in production.

```bash
./tests/scripts/run_single_book.sh --pdf tests/fixtures/sample.pdf --api http://localhost:18080
./tests/scripts/run_batch_test.sh --books-dir tests/fixtures/books --api http://localhost:18080
python3 tests/scripts/check_results.py --file tests/results/batch_results.csv
python3 tests/scripts/check_results.py --file tests/results/single_book_results.json --chart
```

The single script defaults to `tests/fixtures/books/book1.pdf`. It uploads through `POST /v1/jobs`, polls `GET /v1/ops/jobs/{id}` every five seconds, reads stages and chunks, downloads `sft_pairs.jsonl`, computes SHA-256, and saves `tests/results/single_book_results.json`. Downloaded data is in `tests/results/downloads/`. Use `--timeout` (seconds) or `--poll` (seconds) to change waiting. `--results-dir` changes the output directory.

The batch script submits and monitors up to three PDFs concurrently by default. Use `--concurrency N` (1–32) to change that limit; for example, `./tests/scripts/run_batch_test.sh --books-dir tests/fixtures/books --api http://localhost:18080 --concurrency 3`. The server and LLM Caller still enforce their own capacity limits. Results are appended to `tests/results/batch_results.csv` as books finish, including failures and invalid files. Each script writes a timestamped log in `tests/results/`. A nonzero exit means at least one book failed, was skipped, or no books were found.

During a run, the per-book tqdm bar shows the current OCR, Chunker, SFT, Review or Publish stage. While SFT runs, its label includes completed and total chunk counts. Batch and shadow runs also show how many books have finished. The bar advances when a stage completes; it does not estimate the percentage of work inside a single model request.

## Shadow comparison

Temporal and RabbitMQ need **separate running stacks** with independently configured `OPS_ENGINE` values. This repository's root `docker-compose.yml` starts the old `book2sft` API but does not define a Temporal Server or its Worker, so bring up those legacy dependencies separately before the test. Setting `OPS_ENGINE` on the test process cannot change a running API's engine. The script checks both API health endpoints before uploading any PDF, then reads every `.pdf` in the folder:

```bash
./tests/scripts/run_shadow_compare.sh \
  --books-dir tests/fixtures/books \
  --temporal-api http://localhost:8088 \
  --rabbit-api http://localhost:18080
```

The report is `tests/results/shadow_compare.json`. Each book must complete on both stacks, and both chunk and SFT pair count differences must be **strictly below 5%**. Checksums are reported for inspection; stochastic model outputs can produce different checksums even when counts agree. Do not interpret matching counts as exact content parity. The older `--pdf1/--pdf2/--pdf3` form remains available for selecting exactly three files.

## Results and troubleshooting

`single_book_results.json` contains job ID, final status, `stage_seconds` for OCR/Chunker/SFT/Review/Publish, chunk and pair counts, SHA-256 checksum, download URL, total seconds, and any error. The CSV contains one row per PDF with the corresponding stage timings and error. The shadow JSON contains both runs and percentage differences. Generated results and downloaded books are ignored by Git.

SFT time is wall-clock time from the first SFT attempt through completion of the last chunk, including parallel work and retries. Older databases that reported `sft: 0.0` are corrected by Tracker migration `003_sft_stage_started.sql`.

- `API unavailable`: start the stack, check `--api`, and verify `GET /ready`.
- `HTTP 401/403`: set `OPS_API_TOKEN` for the target stack.
- `invalid or missing PDF`: check the path and `%PDF-` header. The batch run records this as skipped.
- `timed out`: inspect the per-script log, job status, worker queues, and model configuration; increase `--timeout` for large books.
- `checksum mismatch`: the downloaded bytes differ from the API checksum; inspect artifact storage and do not accept that run.
- `HTTP 413` at upload: rebuild/restart the frontend with its 500 MiB nginx body limit; the API also enforces `MAX_UPLOAD_MB` (default 500).
- `Chunker ... LLM_MODEL_DISCOVERY_ERROR`: set `CHUNKER_LLM_MODEL` to an explicit model ID in `deploy/env/chunker-worker.env`, and verify `llm-caller` can reach the configured model endpoint. A model reachable through a proxy on the host's `127.0.0.1` is not automatically reachable from a Docker container.
- `SFT ... model ... does not exist`: set `VLLM_MODEL_NAME` in `deploy/env/sft-worker.env` to the real model ID, then recreate the SFT worker containers.
- A shadow failure on an unavailable Temporal endpoint is expected until a separate Temporal stack exists.

The test suite can verify script logic without an LLM: `python3 -m pytest -q tests/test_standalone_scripts.py`. It starts a local fake API and exercises single, batch, shadow, result reader, and invalid PDF handling. This validates the scripts, not a real Book2SFT pipeline.

For a light model connectivity check through the test-only SOCKS5 proxy, use `python3 tools/acceptance/model_connection_probe.py --env .env --proxy socks5h://localhost:1080 --chat`. The probe sends one output token. Proxy settings belong to this test command, not production code.

If the test model is reachable only through SOCKS5 on host `127.0.0.1:1080`, put `ALL_PROXY=socks5://host.docker.internal:1081` in ignored `deploy/env/llm-caller.env` and recreate `llm-caller`. The three runner scripts now open a relay bound only to Docker's host-gateway address, verify `/v1/models` from inside the caller, run the test, and close the relay. They fail before uploading a PDF when the proxy is unavailable. You do not need a separate `socat` terminal. Set `BOOK2SFT_TEST_SOCKS_HOST`, `BOOK2SFT_TEST_SOCKS_PORT`, or `BOOK2SFT_CALLER_CONTAINER` only if your local test setup differs. The relay and proxy env are for the disposable test stack only; production does not use either.
