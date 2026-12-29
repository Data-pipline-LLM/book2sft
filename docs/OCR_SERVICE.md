# OCR API — Simple UI Integration Guide

This document is everything a UI developer needs to connect to the OCR backend. No backend knowledge is required.

## What You Can Do

| User action                     | What the UI sends                    | What the API returns                     |
| ------------------------------- | ------------------------------------ | ---------------------------------------- |
| Convert an image to text        | PNG, JPG, WEBP, or TIFF              | JSON containing text and positions       |
| Convert an online image to text | Public image URL                     | JSON containing text and positions       |
| Convert a PDF to text           | PDF file                             | JSON grouped by page                     |
| Convert an image or PDF to Word | Image, PDF, or image URL             | Downloadable `.docx` file                |
| Get the complete output package | Image, PDF, or image URL             | `.zip` containing Word and OCR artifacts |
| Process many files              | Up to 10 separate files in one batch | Progress and separate Word/ZIP downloads |

The normal UI flow is:

1. Check that the API is online.
2. Send an image or PDF to OCR.
3. Show and optionally edit the returned text in the UI.
4. Ask the export endpoint for a Word or ZIP download.

## Before You Start

The default backend address is:

```text
https://ocr.api.aiengines.ir
```

Configure the frontend server environment:

```bash
NEXT_PUBLIC_OCR_API_BASE_URL=https://ocr.api.aiengines.ir
NEXT_PUBLIC_OCR_API_KEY=your_ocr_api_key
```

Replace this address if the backend is installed on another server. The API requires an API key. OCR backend calls bypass the shared `uikit/createApi` client so the Keycloak `Authorization: Bearer ...` header is not attached. The UI sends requests directly to the OCR API and authenticates them only with the configured key in the `Authorization: Bearer ...` request header. Because these requests originate in the browser, the key is visible to browser users and must be available at build time.

Verify the connection:

```bash
curl -sS -H "Authorization: Bearer $NEXT_PUBLIC_OCR_API_KEY" https://ocr.api.aiengines.ir/health
```

```json
{ "status": "ok" }
```

If this request fails, do not allow the user to start an upload. Show a “service unavailable” message. Interactive backend documentation is also available at `https://ocr.api.aiengines.ir/docs`.

## 1. Convert an Image to Text

Use this when the UI needs JSON text to display, edit, search, or highlight. Send `multipart/form-data` and provide either `image_file` or `image_url`, not both.

### Image upload

```bash
curl -sS -H "Authorization: Bearer $NEXT_PUBLIC_OCR_API_KEY" -X POST https://ocr.api.aiengines.ir/ocr/image \
  -F "image_file=@/absolute/path/page.png" \
  -F "prompt_mode=prompt_layout_all_en" \
  -F "post_correct=false" \
  -F "fitz_preprocess=false" \
  -F "annotate_bboxes_if_missing=false"
```

### Public image URL

```bash
curl -sS -H "Authorization: Bearer $NEXT_PUBLIC_OCR_API_KEY" -X POST https://ocr.api.aiengines.ir/ocr/image \
  -F "image_url=https://example.com/page.png" \
  -F "prompt_mode=prompt_layout_all_en" \
  -F "post_correct=false"
```

### Image response

The response always has a `cells` array. One cell is one detected content block, such as a paragraph, heading, table, formula, or picture. Cells are returned in reading order.

```json
{
  "cells": [
    {
      "category": "Text",
      "text": "Recognized text",
      "bbox": [19, 3, 635, 119],
      "data_label": "Text",
      "chandra_label": "Text",
      "order": 0,
      "bbox_norm": [29.0, 3.0, 964.0, 114.0]
    }
  ]
}
```

For a basic text editor, join or display `cells[].text`. For a document-layout view, use each cell's `bbox` to draw a box over the source image.

## 2. Convert a PDF to Text

Use this when the UI needs editable text separated by PDF page.

```bash
curl -sS -H "Authorization: Bearer $NEXT_PUBLIC_OCR_API_KEY" -X POST https://ocr.api.aiengines.ir/ocr/pdf \
  -F "pdf_file=@/absolute/path/book.pdf" \
  -F "prompt_mode=prompt_layout_all_en" \
  -F "post_correct=false" \
  -F "quality_retry=true" \
  -F "quality_max_retries=1"
```

### PDF response

```json
{
  "pages": [
    {
      "page_no": 0,
      "cells": [
        {
          "category": "Section-header",
          "text": "Chapter title",
          "bbox": [80, 60, 520, 110],
          "data_label": "Section-header",
          "chandra_label": "Section-header",
          "order": 0,
          "bbox_norm": [125.0, 57.0, 812.0, 105.0]
        }
      ]
    }
  ],
  "session_id": "server-generated-id"
}
```

`page_no` is zero-based. Save `session_id`: sending it to the PDF export endpoint lets the backend reuse the completed OCR result instead of running OCR again.

## Understanding the OCR Response

The UI only needs `category`, `text`, and optionally `bbox`. The backend may return the other fields, so the UI should not reject a response because it contains extra fields.

```ts
type BBox = [number, number, number, number]; // [x1, y1, x2, y2]

interface OcrCell {
  category: string;
  text: string;
  bbox?: BBox; // pixel coordinates on the source image
  order?: number; // zero-based reading order
  data_label?: string; // original model label
  chandra_label?: string;
  bbox_norm?: BBox; // model coordinates, normally on a 0..1000 scale
  bbox_missing?: boolean;
  html?: string; // present for tables; normally the same value as text
  plain_text?: string; // readable table text without HTML
}

interface OcrPage {
  page_no: number;
  cells: OcrCell[];
}
```

`category` is a display/layout label, not a fixed enum. Common values include `Text`, `Section-header`, `Table`, `List-item`, `Formula`, `Picture`, `Caption`, `Page-header`, `Page-footer`, and `Table-of-contents`. The UI must gracefully display unknown future values.

For a `Table` cell, render `html` only after sanitizing it. Use `plain_text` for a text-only editor or fallback. Math may be returned as LaTeX inside `text`. Empty `cells` is a valid result when the page has no recognized content.

## OCR Options

All options are optional. With multipart forms, boolean values must be strings: send `"true"` or `"false"`.

| Field                        | Used by   | Default                | Brief explanation                                                                                          |
| ---------------------------- | --------- | ---------------------- | ---------------------------------------------------------------------------------------------------------- |
| `prompt_mode`                | Image/PDF | `prompt_layout_all_en` | Selects the OCR prompt. Use the default unless the user explicitly chooses another prompt.                 |
| `post_correct`               | Image/PDF | `false`                | Runs optional Persian spelling/OCR correction. It improves some Persian text but adds processing time.     |
| `fitz_preprocess`            | Image     | `false`                | Preprocesses the image before OCR. Leave off normally; offer it as an advanced option for difficult scans. |
| `annotate_bboxes_if_missing` | Image     | `false`                | Tries to create boxes when the OCR model did not return them. Enable when the UI depends on highlighting.  |
| `quality_retry`              | PDF       | server setting         | Retries PDF pages that appear low quality. Recommended for important documents.                            |
| `quality_max_retries`        | PDF       | server setting         | Maximum retry count from `0` to `3`. The UI currently uses `1`.                                            |

Get the supported prompt names:

```bash
curl -sS -H "Authorization: Bearer $NEXT_PUBLIC_OCR_API_KEY" https://ocr.api.aiengines.ir/prompts
```

Use the returned list to fill a prompt selector. If the UI does not have a selector, always send `prompt_layout_all_en`.

## 3. Convert an Image or PDF to Word/ZIP

Use export after OCR when the user clicks “Download Word” or “Download ZIP”. Export responses are binary files, not JSON. Always use `-o` with curl or `response.blob()` in the browser.

### Export an uploaded image

```bash
curl -f -H "Authorization: Bearer $NEXT_PUBLIC_OCR_API_KEY" -X POST https://ocr.api.aiengines.ir/ocr/export/image \
  -F "image_file=@/absolute/path/page.png" \
  -F "return_type=docx" \
  -F "force_rtl=true" \
  -F "base_font_name=B Badr" \
  -F "post_correct=false" \
  -o document.docx
```

### Export an uploaded PDF and reuse its OCR session

```bash
curl -f -H "Authorization: Bearer $NEXT_PUBLIC_OCR_API_KEY" -X POST https://ocr.api.aiengines.ir/ocr/export/pdf \
  -F "pdf_file=@/absolute/path/book.pdf" \
  -F "session_id=SESSION_ID_FROM_OCR_PDF" \
  -F "return_type=zip" \
  -F "force_rtl=true" \
  -F "base_font_name=B Badr" \
  -o document.zip
```

Use `return_type=docx` for a Word file or `return_type=zip` for the complete artifact package. The ZIP also contains the generated DOCX.

Important export options:

| Field                     | Default        | Brief explanation                                                          |
| ------------------------- | -------------- | -------------------------------------------------------------------------- |
| `return_type`             | `docx`         | Use `docx` for Word or `zip` for the complete package.                     |
| `session_id`              | empty          | PDF only. Reuses an earlier `/ocr/pdf` result and avoids a second OCR run. |
| `force_rtl`               | `true`         | Makes the Word document right-to-left. Keep enabled for Persian/Arabic.    |
| `base_font_name`          | `B Badr`       | Font used in the generated Word document.                                  |
| `post_correct`            | `false`        | Applies optional Persian correction before export.                         |
| `frontmatter_enabled`     | server setting | Enables optional generated front matter/table of contents.                 |
| `include_layout_previews` | `false`        | Adds layout previews to the generated output.                              |
| `add_cells_summary`       | `true`         | Adds the OCR cell summary used by the exporter.                            |
| `try_rebuild_tables`      | `true`         | Tries to convert detected HTML tables into editable Word tables.           |

### Export a public image URL

This endpoint uses JSON rather than multipart form data.

```bash
curl -f -H "Authorization: Bearer $NEXT_PUBLIC_OCR_API_KEY" -X POST https://ocr.api.aiengines.ir/ocr/export/url \
  -H "Content-Type: application/json" \
  -d '{
    "image_url": "https://example.com/page.png",
    "return_type": "docx",
    "post_correct": false,
    "force_rtl": true,
    "base_font_name": "B Badr"
  }' \
  -o document.docx
```

## 4. Process Multiple or Large Files

Use batch jobs for several files or long PDFs so the UI can show progress instead of waiting on one long HTTP response. Each uploaded file becomes one independent job. The default server limit is 10 files per `batch_id`; files and results expire after 24 hours.

### Create a job

```bash
curl -sS -H "Authorization: Bearer $NEXT_PUBLIC_OCR_API_KEY" -X POST https://ocr.api.aiengines.ir/ocr/batch-jobs \
  -F "file=@/absolute/path/book.pdf" \
  -F "batch_id=my-ui-batch-001" \
  -F "prompt_mode=prompt_layout_all_en" \
  -F "post_correct=false" \
  -F "quality_retry=true" \
  -F "quality_max_retries=1"
```

Success returns HTTP `202` and one job object:

```json
{
  "id": "job-id",
  "batch_id": "my-ui-batch-001",
  "name": "book.pdf",
  "kind": "pdf",
  "size": 358400,
  "status": "queued",
  "stage": "queued",
  "progress": 0,
  "upload_progress": 100,
  "page_count": 12,
  "processed_pages": 0,
  "estimated_seconds": 14.4,
  "created_at": "2026-07-20T12:00:00+00:00",
  "started_at": null,
  "completed_at": null,
  "expires_at": "2026-07-21T12:00:00+00:00",
  "error": null,
  "cancel_requested": false,
  "downloads": { "zip": null, "docx": null }
}
```

Possible `status` values are `queued`, `processing`, `completed`, `failed`, and `cancelled`. Possible processing `stage` values include `queued`, `preparing`, `ocr`, `word`, `package`, `completed`, `failed`, and `cancelled`.

### Poll jobs

```bash
curl -sS -H "Authorization: Bearer $NEXT_PUBLIC_OCR_API_KEY" "https://ocr.api.aiengines.ir/ocr/batch-jobs?ids=JOB_ID_1,JOB_ID_2"
```

```json
{ "jobs": [{ "id": "JOB_ID_1", "status": "processing", "progress": 42 }] }
```

The actual objects in `jobs` contain all fields shown in the create response. Poll every 1–2 seconds, or use Server-Sent Events:

```text
GET /ocr/batch-jobs/events?ids=JOB_ID_1,JOB_ID_2
```

Each SSE message is `data: {"jobs":[...]}`.

### Download, cancel, or retry

```text
GET  /ocr/batch-jobs/{job_id}/download/docx
GET  /ocr/batch-jobs/{job_id}/download/zip
POST /ocr/batch-jobs/{job_id}/cancel
POST /ocr/batch-jobs/{job_id}/retry
```

Download URLs become non-null only when `status` is `completed`. Retry is allowed only for `failed` or `cancelled` jobs.

## Errors

Most API errors use this JSON shape:

```json
{ "detail": "Human-readable error message" }
```

FastAPI validation errors use an array in `detail`:

```json
{
  "detail": [
    {
      "loc": ["body", "pdf_file"],
      "msg": "Field required",
      "type": "missing"
    }
  ]
}
```

Important status codes:

- `400`: missing/invalid file, URL, or option
- `413`: batch upload exceeds the configured size limit
- `422`: invalid form value or JSON validation failure
- `404`: batch job/artifact not found or expired
- `409`: retry requested for a job that is not failed/cancelled
- `500`: OCR or export processing failure

On every non-2xx response, read JSON when possible and show `detail`. Do not assume `detail` is always a string.

## Browser Integration Notes

- For multipart requests, use `FormData` and do **not** manually set the `Content-Type` header; the browser adds the boundary.
- For JSON requests, set `Content-Type: application/json`.
- Treat OCR/export calls as long-running and support cancellation with `AbortController`.
- Use `response.json()` for OCR and job endpoints; use `response.blob()` for DOCX/ZIP downloads.
- Keep cell order from the response. Use `bbox` to draw overlays on the original image.
- The Next.js UI sends OCR requests directly to `NEXT_PUBLIC_OCR_API_BASE_URL` using native `fetch`, not the authenticated `uikit/createApi` client. Every request to the OCR API origin includes `Authorization: Bearer <NEXT_PUBLIC_OCR_API_KEY>`. Any caller-provided `Authorization` value is overwritten so a Keycloak token cannot replace the OCR token. Download requests also use authenticated `fetch` calls instead of plain anchor navigation so the API-key header is included.
- The OCR backend CORS configuration must allow the `Authorization` request header for the frontend origin.

Minimal frontend types:

```ts
interface ImageOcrResponse {
  cells: OcrCell[];
}
interface PdfOcrResponse {
  pages: OcrPage[];
  session_id: string;
}
interface ApiError {
  detail: string | Array<Record<string, unknown>>;
}
```

## UI Developer Checklist

- Store the backend base URL in an environment variable.
- Check `/health` before enabling uploads.
- Accept PDF, PNG, JPG/JPEG, WEBP, TIFF; the current single-file UI limit is 100 MB.
- Choose `/ocr/image` for an image or URL and `/ocr/pdf` for a PDF.
- Display `cells[].text`; use `bbox` only when drawing highlights.
- Save the PDF `session_id` and pass it back during PDF export.
- Read OCR responses as JSON and export responses as Blob/file data.
- Display `detail` from non-2xx error responses.
- Use batch jobs for several files or long documents, then poll or listen with SSE.
- Enable download buttons only when the batch status becomes `completed`.

## Verified Example

The image curl example was previously tested on July 20, 2026 using `test_books_hard_images/test/1.png`:

```text
HTTP 200
Response size: 4408 bytes
Top-level response: { "cells": [...] }
Observed cell fields: category, text, bbox, data_label, chandra_label, order, bbox_norm
```

## OCR authentication test

OCR requests are sent directly to `https://ocr.api.aiengines.ir` with the configured `NEXT_PUBLIC_OCR_API_KEY` as a Bearer token:

```http
Authorization: Bearer <NEXT_PUBLIC_OCR_API_KEY>
```
