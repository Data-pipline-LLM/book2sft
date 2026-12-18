# Active blockers

The OCR source question is resolved: the user authorized reusing the existing
Chunker `ocr-only` HTTP call in a separate OCR worker. See
`docs/EXTERNAL_CONTRACTS.md`.

| Blocker | Evidence | Needed to unblock |
| --- | --- | --- |
| Full native workflow test needs isolated infrastructure | `tests/test_workflow.py::NativeServerCase` skipped; `reports/phase0/pytest-base.txt` | Isolated test PostgreSQL, Temporal and S3/MinIO endpoints and credentials. Docker access works outside sandbox, but Compose depends on absent sibling repositories. |
| Baseline formatting gate is red | `reports/phase0/black-recheck.txt`: 39 existing files would be reformatted | Make a separately reviewed formatting-only baseline commit or adopt explicit scope for unchanged legacy files, then rerun the gate. |
| Existing tracked secrets in Git history | Removal commit `a7c5cf5`; populated sensitive variable names were counted without displaying values | Rotate affected credentials and decide whether to rewrite Git history after assessing collaborators and remotes. |

Phase 1 is blocked by the Phase 0 gate. No production data was changed.
