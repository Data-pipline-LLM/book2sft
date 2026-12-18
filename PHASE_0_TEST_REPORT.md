# Phase 0 test report

Run against Book2SFT commit `cf4175bb55b602ecbe7656b694ced2b333d7f79f` on 2026-12-18. Captured command output is retained under `reports/phase0/`.

| Command | Result | Evidence |
| --- | --- | --- |
| `python -m pytest -q` | 35 passed, 1 failed, 1 skipped | `reports/phase0/pytest-recheck.txt` |
| `python -m tools.golden.capture` | Golden matched | `reports/phase0/golden-recheck.txt` |
| `black --check backend tests tools` | 39 files require formatting | `reports/phase0/black-recheck.txt` |

The failing test `WorkflowCase.test_service_request_cache_cancel_and_interruption` requires `Data-construction-pipeline/services/ops_control.py`. The sibling repository is checked out at `1bce138dffda1788643ed4ec474fb8d04c9d5c4e`; that path exists in external commit `4b7f410` on `origin/feature/pipeline-edits`, but not in the current checkout. The skipped `NativeServerCase` requires explicit isolated Temporal, PostgreSQL, and S3 test endpoints. These are unverified, not passing results.

Phase 0 exit criteria are not met; no baseline tag or phase 1 move has been made.

## Supplied checkout pinned and tested

With user authorization, `external_codes/Data-construction-pipeline` was detached at `4b7f4101e8dbffd9b8f5710a2282c7b83024133c`. `tests/test_workflow.py` now reads the supplied checkout, with the original sibling layout as a fallback. `pytest.ini` limits root collection to this repository's `tests/`; external test suites have their own import setup. `external_codes/` is excluded from Git and Docker build contexts.

| Command | Result | Evidence |
| --- | --- | --- |
| `python -m pytest -q tests/test_workflow.py` | 8 passed, 1 skipped | `reports/phase0/workflow-pinned-external.txt` |
| `python -m pytest -q` | 36 passed, 1 skipped | `reports/phase0/pytest-pinned-external.txt` |
| `python -m unittest discover -s tests -q` | 37 run, 1 skipped | `reports/phase0/unittest-pinned-external.txt` |
| `python -m tools.golden.capture` | Golden matched | `reports/phase0/golden-pinned-external.txt` |

The user explicitly accepted skipping the native infrastructure test for this step. That test remains marked skipped rather than passed. Phase 0 still lacks a true HTTP SSE reconnect capture, migration checksum parity coverage, a passing formatting gate, and a baseline tag. Its gate remains open.

## Isolated compatible-revision check

The user supplied `external_codes/Data-construction-pipeline` at `1bce138dffda1788643ed4ec474fb8d04c9d5c4e`. Its local Git history contains `4b7f410`. An isolated `/tmp/book2sft-phase0-compatible/` copy used Book2SFT commit `f59607c` and an archive of that external commit; neither external checkout was modified.

| Command | Result | Evidence |
| --- | --- | --- |
| `python -m pytest -q` in isolated copy | 36 passed, 1 skipped | `reports/phase0/pytest-compatible-external.txt` |
| `python -m tools.golden.capture` in isolated copy | Golden matched | `reports/phase0/golden-compatible-external.txt` |

The native infrastructure case remains skipped. This check proves the missing file explains the local suite failure, but does not prove the old revision is compatible with every production service contract.
