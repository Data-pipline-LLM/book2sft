# Active migration gates

The new LLM caller is implemented but has no real model acceptance evidence.
The timestamped ignored model backup is available for light tests, while
the deployed caller and worker env files are not configured for real books.
The original model settings in worker env files
are no longer used for upstream calls. Real-book parity, shadow comparison,
ten-book acceptance, Temporal drain and production cutover therefore remain
open.
A lightweight `GET /v1/models` through the user-specified test SOCKS5 proxy
returned HTTP 200 using the ignored model backup. The backup's configured
model name was absent from the model list and returned HTTP 404 in a one-token
chat. An explicit test-only choice of a listed model returned HTTP 200 for a
one-token chat. No book processing was run. Production service env files
remain unchanged.
The offline acceptance check currently stops at `ocr-worker.env requires
OCR_LLM_MODEL`. That check made no network request. The user must fill the
gitignored model configuration before real-book acceptance can run.
The newer ignored root `.env` is valid for a light direct model test: metadata
and a one-token chat both returned HTTP 200 through the test proxy. The
service-specific caller/worker env files are still separate, and the proxy
does not run in production configuration. The user requested no heavy model
or OCR test yet, so full-book gates remain open.

| Gate | Current evidence | Needed to close |
| --- | --- | --- |
| Real model and book acceptance | `tools/migration/live_llm_e2e.py`, `tests/test_live_llm_e2e.py`, and `reports/acceptance/model-proxy-probe.txt`. The ignored OCR worker env lacks `OCR_LLM_MODEL`; metadata and a test-only one-token chat returned 200; caller-mediated and book flows are untested. The backup model name is stale. | Configure worker model names and the caller URL/key for the intended environment; validate the caller path before one representative PDF and ten distinct PDFs. Heavy model tests remain deferred. |
| Shadow parity and cutover | Synthetic RabbitMQ completion and ownership probes in `reports/migration/`; Temporal remains available | Compare at least three real books against the incumbent engine, measure load, then drain active Temporal jobs before retirement. |
| Production edge and deployment | Operations API now has Bearer login and one-time admin bootstrap; local tests and `/ops/` assets passed in `reports/migration/{pytest-auth,auth-stack-smoke}.txt`. | Add login to the original monitoring UI or direct users to `/ops/`, validate TLS/authenticated ingress, deployed inventory, secrets and backups before routing real traffic. |
| Remote CI and resilience | Local suite, golden and image builds passed; CI workflow exists. Disposable object restore and RabbitMQ restart passed in `reports/migration/{minio-restore-drill,rabbit-restart-drill}.txt`. | Observe a remote CI run, active-job chaos and full object-store restore. |
| Historical credentials | Tracking removed in `a7c5cf5`; historical Git objects may still contain values | Rotate affected credentials and decide whether Git history needs rewriting after assessing remotes and collaborators. |

No production data was changed or cut over. Local checks do not close the real-model, production or retirement gates.
