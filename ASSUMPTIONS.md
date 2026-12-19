# Assumptions

- The new Compose stack keeps the existing operations API external through
  `LEGACY_API_URL` until the legacy cutover gate. Root `.env.example` still
  documents the legacy application; real configuration for each new service
  lives in its ignored `deploy/env/<service>.env` file. This avoids changing
  the legacy startup contract while new traffic is still being verified.

- OCR worker will use the existing Chunker `/v1/jobs` API with
  `X-Chunker-Mode: ocr-only`, as confirmed by the user. It remains a separate
  queue consumer and service while the external OCR implementation stays in
  the supplied Chunker code.

- Phase 0 uses the currently checked out ops API as the behavior baseline because no isolated staging stack is available yet. The local ASGI golden is valid for those routes only; production and legacy parity remain unverified.
- The three tracked `.env.staging.*` snapshots are local operational data. Removing them from Git index while retaining local files is the least destructive way to stop future tracking. Existing Git history still needs credential rotation and an owner-reviewed history cleanup if required.
- The sibling `Data-construction-pipeline` checkout is present but at a revision lacking `services/ops_control.py`; commit `4b7f410` on `origin/feature/pipeline-edits` contains it. The failing test remains enabled. No external checkout or contract is changed without a confirmed compatible pin.
- Black's current default format would rewrite 39 existing files. Phase 0 records the baseline failure and defers bulk formatting to a separately reviewed change because a large formatting diff would obscure behavior comparison.
