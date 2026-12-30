# Phase 0 self review

## Ops-api container path review (2026-12-20)

The relocated API passed local tests but the first full Compose startup
failed: `os.getenv` eagerly evaluated a fallback using
`Path(__file__).parents[4]`, which does not exist in the shallow image path.
The fix resolves the env override before computing a local fallback. A new
endpoint test substitutes the shallow `/app/ops_api` path and would fail with
the original expression. The rebuilt full stack became healthy; this check
still does not exercise a real-book job.

## LLM retry isolation review (2026-12-20)

An adversarial review found that keeping all failed model requests unacknowledged
in the primary RabbitMQ channel could exhaust its prefetch allowance, blocking
fresh work despite the local feedback queue. Retry messages now use a separate
durable queue and consumer channel. The mocked transport test exercises five
total attempts; a second test forces retry publication to fail and verifies
the original delivery is requeued without acknowledgement. These tests do not
exercise a live LLM or prove recovery of an active request after a broker crash.

Independent diff reviewer found that shape-only golden hashes would miss changed response values. `tools/golden/capture.py` now hashes stable JSON bodies as well as shapes; `reports/phase0/golden-verify.txt` confirms the updated baseline matches. Dynamic job IDs are excluded from value hashing. SSE replay uses the route endpoint and async iterator directly, so HTTP header binding and real network reconnect remain unverified.

Mutation checks ran in an isolated `/tmp/book2sft-phase0-mutation` copy, with each original file restored after the probe. `reports/phase0/mutation-results.txt` records five deliberate faults and five red targeted tests:

| Guard | Mutation | Target test |
| --- | --- | --- |
| Epoch fence | Remove epoch equality from `finish_chunk` | `test_epoch_fences_late_result_while_job_still_running` |
| Dedup | Ignore existing create key | `test_idempotency` |
| Outbox | Leave delivered command pending | `test_outbox_duplicate_transport_and_control_priority` |
| Lease | Accept a stale stage lease | `test_stage_lease_rejects_stale_chunk_claim` |
| Crash recovery | Keep prior attempt running | `test_recover_claims_interrupts_old_worker` |

The response baseline covers current ops API only. No application logic changed. The tracked `.env.staging.*` snapshots were a Git exposure risk; `a7c5cf5` removed them from current tracking. History and image contents have not been scrubbed.
