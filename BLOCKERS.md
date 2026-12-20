# Active migration gates

The new LLM caller is implemented but has no real model acceptance evidence:
the user will supply its model URL and credentials later and explicitly asked
to defer connection testing. The original model settings in worker env files
are no longer used for upstream calls. Real-book parity, shadow comparison,
ten-book acceptance, Temporal drain and production cutover therefore remain
open.
The offline acceptance check currently stops at `ocr-worker.env requires
OCR_LLM_MODEL`. No model endpoint was contacted. The user must fill the
gitignored model configuration before real-book acceptance can run.

| Gate | Current evidence | Needed to close |
| --- | --- | --- |
| Real model and book acceptance | `tools/migration/live_llm_e2e.py` and `tests/test_live_llm_e2e.py`; local suite in `reports/migration/pytest-config-audit.txt`. The disposable stack is healthy in `reports/migration/recovered-stack-local.txt`. The current ignored OCR worker env lacks `OCR_LLM_URL` and `OCR_LLM_MODEL`; the other model values have not been connection-tested. | Fill the OCR values and confirm the model endpoints are ready, then run one representative PDF and ten distinct PDFs. The user deferred LLM connection testing. |
| Shadow parity and cutover | Synthetic RabbitMQ completion and ownership probes in `reports/migration/`; Temporal remains available | Compare at least three real books against the incumbent engine, measure load, then drain active Temporal jobs before retirement. |
| Production edge and deployment | Operations API now has Bearer login and one-time admin bootstrap; local tests and `/ops/` assets passed in `reports/migration/{pytest-auth,auth-stack-smoke}.txt`. | Add login to the original monitoring UI or direct users to `/ops/`, validate TLS/authenticated ingress, deployed inventory, secrets and backups before routing real traffic. |
| Remote CI and resilience | Local suite, golden and image builds passed; CI workflow exists. Disposable object restore and RabbitMQ restart passed in `reports/migration/{minio-restore-drill,rabbit-restart-drill}.txt`. | Observe a remote CI run, active-job chaos and full object-store restore. |
| Historical credentials | Tracking removed in `a7c5cf5`; historical Git objects may still contain values | Rotate affected credentials and decide whether Git history needs rewriting after assessing remotes and collaborators. |

No production data was changed or cut over. Local checks do not close the real-model, production or retirement gates.
