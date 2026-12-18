# Active blockers

| Blocker | Evidence | Needed to unblock |
| --- | --- | --- |
| Sibling `Data-construction-pipeline` checkout lacks required contract file | `reports/phase0/pytest-recheck.txt`; current checkout `1bce138dffda1788643ed4ec474fb8d04c9d5c4e` lacks `services/ops_control.py`. The file exists in commit `4b7f410` on `origin/feature/pipeline-edits`. | Use a compatible pinned external checkout for staging, then rerun the full suite. Do not silently change the external repository. |
| Full native workflow test needs isolated infrastructure | `tests/test_workflow.py::NativeServerCase` skipped; `reports/phase0/pytest-base.txt` | Isolated test PostgreSQL, Temporal and S3/MinIO endpoints and credentials. Docker access works outside sandbox, but Compose depends on absent sibling repositories. |
| Baseline formatting gate is red | `reports/phase0/black-recheck.txt`: 39 existing files would be reformatted | Make a separately reviewed formatting-only baseline commit or adopt explicit scope for unchanged legacy files, then rerun the gate. |
| Existing tracked secrets in Git history | Removal commit `a7c5cf5`; populated sensitive variable names were counted without displaying values | Rotate affected credentials and decide whether to rewrite Git history after assessing collaborators and remotes. |

Phase 1 is blocked by the Phase 0 gate. No production data was changed.
