# External HTTP contracts observed in source

Source: archived `backend/ops/pipeline_adapter.py`,
`archive/legacy-backend/backend/main.py`, and the read-only `external_codes/`
checkouts. These are the historical external calls preserved
for the legacy path. The current Rabbit OCR adapter uses the separate service
documented below; see `docs/EMBEDDED_PROCESSORS.md` for other stages.

## Current OCR adapter

The Rabbit OCR worker uses the separate service described in `OCR_SERVICE.md`:
`POST /ocr/pdf` with multipart field `pdf_file` and
`Authorization: Bearer <OCR_API_KEY>`. It maps the returned `pages[].cells[]`
to the Chunker input `pages[].blocks[]`. Local tests may set `OCR_PROXY_URL`;
production leaves it unset.

## Historical OCR and Chunker

Both stages currently use `CHUNKER_BASE_URL`. OCR posts a PDF to `POST /v1/jobs`
as multipart field `pdf_file` with `X-Chunker-Mode: ocr-only`; Chunker posts the
saved `ocr.json` as multipart field `ocr_file` through the same endpoint. Requests carry `X-Service-Token`,
`X-Operation-ID`, `X-Input-SHA256`, `X-Book-ID`, and `X-Job-ID`. The response
provides `job_id`. The caller polls `GET /v1/jobs/{job_id}` until `status` is
`completed`, `failed`, or `cancelled`, then downloads `ocr.json` or
`chunks.jsonl` from `/v1/jobs/{job_id}/download/{name}`. Cancel uses
`POST /v1/jobs/{job_id}/cancel`. The Chunker implementation exposes these
routes in `external_codes/Chunker_Book/api/main.py`.

There is **no independent OCR checkout** under `external_codes/`. The user
confirmed that the OCR worker should wrap the existing `ocr-only` Chunker call.

## SFT

The legacy caller posts to `SFT_ORCHESTRATOR_BASE_URL/run` and
`/select_instruction_book` (see `archive/legacy-backend/backend/main.py`). Ops
stage calls inherit that behavior from the legacy backend and add
`X-Service-Token`, `X-Operation-ID`,
`X-Book-ID`, and `X-Job-ID` per chunk. Cancellation calls
`POST /v1/ops/requests/{operation}/cancel`. Request deduplication and cancel
handling are in read-only `external_codes/Data-construction-pipeline/services/ops_control.py`.

The legacy adapters retain these calls while existing Temporal jobs drain.
