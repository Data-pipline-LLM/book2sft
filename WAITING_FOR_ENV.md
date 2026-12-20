# Waiting for model environment

The requested offline priorities are complete. No real LLM connection or
real-book acceptance has been run. The current offline check stops at
`ocr-worker.env requires OCR_LLM_MODEL`.

Fill the **gitignored** files under `deploy/env/`, using the corresponding
`.env.example` files as templates:

| Purpose | Current Rabbit architecture variable | File |
| --- | --- | --- |
| OCR model name | `OCR_LLM_MODEL` | `ocr-worker.env` |
| Chunker model name | `CHUNKER_LLM_MODEL` | `chunker-worker.env` |
| SFT model name | `VLLM_MODEL_NAME` | `sft-worker.env` |
| Shared upstream URL | `LLM_BASE_URL` | `llm-caller.env` |
| Separate OCR URL | `LLM_OCR_BASE_URL` | `llm-caller.env` |
| Separate Chunker URL | `LLM_CHUNKER_BASE_URL` | `llm-caller.env` |
| Separate SFT URL | `LLM_SFT_BASE_URL` | `llm-caller.env` |
| Upstream key, if required | `LLM_API_KEY` or per-profile `LLM_*_API_KEY` | `llm-caller.env` |

Use either `LLM_BASE_URL` or all three separate URLs. Set
`USE_MOCK_MODEL=0` in `sft-worker.env`. Align RabbitMQ and MinIO credentials
with `infra.env`; the offline checker verifies this without printing secrets.

The names `OCR_LLM_URL`, `SFT_LLM_URL` and `SFT_LLM_MODEL` from the earlier
instruction are **not consumed** by the current Rabbit workers. Model URLs
live in `llm-caller.env` so workers cannot connect directly to the LLM.
`VLLM_MODEL_NAME` is the current SFT model-name variable.

After filling env, run the no-network configuration check:

```bash
python -m tools.migration.live_llm_e2e
```

Then follow [docs/TESTING_GUIDE.md](docs/TESTING_GUIDE.md) for one book, ten
books and the three-book shadow comparison. Until env is ready, no real-book
or LLM connection test should run.
