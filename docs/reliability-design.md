# Reliability design

What can go wrong between "an email arrived" and "one ledger row exists", and what each build
does about it. Every code-first guarantee has a test in `tests/`; the test names are given.

## Idempotency

- **Key:** sha256(message id + "\n" + sha256(PDF bytes)). The same PDF in a new message is a
  new delivery, and then the duplicate rule (same vendor and number) catches it instead.
- **Code-first:** a UNIQUE constraint on the key. A repeat delivery is a no-op with the audit
  event `duplicate_delivery_ignored` and no LLM call.
  `test_same_webhook_delivered_twice_writes_one_ledger_row`,
  `test_folder_watch_ingests_once_and_ignores_redrops`.
- **n8n:** the key is looked up in the `n8n_processed` tab before the row is claimed. Two
  near-simultaneous deliveries of the same message can both pass the lookup; that race is
  documented and not fixed.

## Crash recovery

- **Atomic steps:** each step ends in one SQLite transaction that writes the new status and its
  audit row. After a crash, `resume` (also run every 30 s by `serve`) continues from the last
  committed status. An invoice that reached `extracted` is never sent to the LLM again.
  `test_crash_during_llm_call_resumes_from_received`,
  `test_fresh_llm_is_unused_for_already_extracted_invoice`.
- **Exactly-once ledger:** before every append the pipeline looks up the idempotency key in the
  ledger. A crash after the append but before `posted` is committed leaves one row, and the
  audit records `already_in_ledger`. The same holds for `rejected` rows.
  `test_crash_after_ledger_write_never_double_posts`,
  `test_crash_after_rejected_row_append_leaves_one_row`.
- **Leases:** a worker takes a 600 s lease on an invoice before running it, so two workers never
  run the same invoice, and a dead worker's lease expires. `test_lease_of_a_dead_worker_expires`.
- **n8n:** the intake looks up the ledger before appending and routes an existing row to
  `already_in_ledger`, which writes nothing.

## Retries and dead letters

| Layer | Code-first | n8n |
|---|---|---|
| One call (LLM, Sheets, Telegram) | 3 tries; wait base × 2^(n−1), capped at 30 s, ±25% jitter | 3 tries per node, 3 s apart (guard, Telegram) |
| Transient errors | timeouts, connection errors, HTTP 429 and 5xx, malformed LLM output | node failure |
| After the tries | the invoice goes to `failed` with `retry_from`; `resume` re-runs it after 1, 2, 4 … min (capped at 1 h) | the execution fails |
| Dead letter | after 3 failed runs, or at once on a permanent error (no text layer, HTTP 4xx such as a guard block) | the Error Trigger workflow appends to `n8n_dead_letter` and marks the delivery; re-sending the message retries it |

Without a guard token the code-first LLM client raises a transient error, so invoices wait in
`failed` until a token is configured instead of being dead-lettered.

Tests: `test_transient_llm_errors_are_retried_with_backoff`,
`test_exhausted_retries_fail_then_dead_letter`,
`test_failed_run_recovers_when_the_dependency_comes_back`,
`test_permanent_errors_dead_letter_immediately`,
`test_retry_policy_backoff_is_exponential_and_capped`,
`test_ledger_outage_during_reject_is_retried_by_resume`.

## Exactly-once approvals

- Only an invoice still `awaiting_approval` is decided. A second press, a press on an old card
  or a press after a manual decision is answered and audited as `decision_ignored`.
  `test_reject_is_terminal_and_recorded_once_as_rejected`.
- `resend-approval <id>` sends a fresh card for a waiting invoice; a decision from either card
  is applied once. `test_resend_approval_sends_a_fresh_card_for_a_waiting_invoice_only`.
- Presses are accepted only from the configured chat.
  `test_poll_applies_only_callbacks_from_the_approver_chat`.
- **Shared bot:** each poller owns its presses and never confirms the other build's (see
  [architecture](architecture.md#why-approvals-are-polled)). An applied press is recorded by
  `update_id` before it is handled, so a press that crashes the handler is not applied again.
  `test_code_first_poll_never_confirms_a_pending_n8n_press`,
  `test_both_builds_share_one_bot_without_losing_a_press` (runs the real n8n Code nodes and the
  code-first poller on one fake queue).
- **Overlapping polls:** when another `getUpdates` call overlaps a long poll, Telegram ends it
  with HTTP 409. Nothing was confirmed, so both `serve` and `poll-approvals` log it and poll again
  after 5 s. `test_poll_approvals_loop_retries_after_a_409_and_applies_the_press`.
- **n8n:** the poller decides only a delivery still `awaiting_approval` and records, rather than
  appends, a decided row that already exists. Static data is saved at the end of an execution
  and schedule runs are not locked, so two overlapping poller runs could in principle both
  apply one press. Runs take about 1–5 s against a 20 s interval.

## Known gaps

- A press is lost if no poller of its build runs within about 150 s; `resend-approval` is the
  recovery.
- One `getUpdates` call returns at most 100 updates. More than 100 queued presses of the other
  build would hide newer ones.
- No OCR: image-only PDFs are dead-lettered by design.
