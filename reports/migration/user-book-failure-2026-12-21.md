# Local book test follow-up — 2026-12-21

The user's single PDF upload reached OCR (`completed`) and then failed in Chunker. Six other batch jobs failed in the same phase. Chunker logs identified model discovery timeout through its loopback LLM bridge; `CHUNKER_LLM_MODEL=auto` was still in the disposable worker env. A seventh PDF, 1,612,925 bytes, was rejected by frontend nginx with HTTP 413 before reaching the API.

The frontend now accepts request bodies up to 500 MiB, matching the API's default `MAX_UPLOAD_MB`. A multipart POST containing the previously rejected PDF to a nonexistent `/v1/` route returned HTTP 404 rather than 413 after rebuilding the frontend. The test-only Chunker env now uses the model ID from the root `.env` instead of `auto`.

The local SOCKS5 proxy was forwarded to Docker's host-gateway address only for the test session. With `ALL_PROXY` in the ignored caller env, a model metadata GET from inside `llm-caller` returned HTTP 200. No proxy address or credential was added to production source.

A bounded one-page book test then completed OCR in 0.093 seconds and Chunker in 122.484 seconds. The job still failed after Chunker because an SFT worker was configured with the stale model ID `probe-model`; the upstream returned HTTP 404 and named a different valid model alias. The ignored SFT env was updated to the same model ID used by the successful lightweight proxy probe, and all three SFT workers were recreated. A full book rerun after this SFT correction remains unverified.

At the end of this check, neither the host SOCKS5 listener on `127.0.0.1:1080` nor the temporary host-gateway forwarder on port 1081 was listening. A live model run therefore requires those test listeners to be available again. The test scripts now identify failed SFT chunks in their result errors; generated result files remain ignored by Git.
