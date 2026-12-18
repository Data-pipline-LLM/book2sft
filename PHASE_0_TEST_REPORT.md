# Phase 0 test report

Run against Book2SFT commit `cf4175bb55b602ecbe7656b694ced2b333d7f79f` on 2026-12-18. Captured command output is retained under `reports/phase0/`.

| Command | Result | Evidence |
| --- | --- | --- |
| `python -m pytest -q` | 35 passed, 1 failed, 1 skipped | `reports/phase0/pytest-recheck.txt` |
| `python -m tools.golden.capture` | Golden matched | `reports/phase0/golden-recheck.txt` |
| `black --check backend tests tools` | 39 files require formatting | `reports/phase0/black-recheck.txt` |

The failing test `WorkflowCase.test_service_request_cache_cancel_and_interruption` requires `Data-construction-pipeline/services/ops_control.py`. The sibling repository is checked out at `1bce138dffda1788643ed4ec474fb8d04c9d5c4e`; that path exists in external commit `4b7f410` on `origin/feature/pipeline-edits`, but not in the current checkout. The skipped `NativeServerCase` requires explicit isolated Temporal, PostgreSQL, and S3 test endpoints. These are unverified, not passing results.

Phase 0 exit criteria are not met; no baseline tag or phase 1 move has been made.
