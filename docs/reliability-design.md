# Reliability design

What can go wrong between "an email arrived" and "one ledger row exists", and what each build
does about it. Every guarantee below has a test in `tests/`; the test names are given. The
ledger promise is: at most one row per idempotency key, verified by lookup before every append
attempt.

## Idempotency

- **Key:** sha256(message id + "\n" + sha256(PDF bytes)). The same PDF in a new message is a
  new delivery, and then the duplicate rule (same vendor and number) catches it instead.
- **Code-first:** a UNIQUE constraint on the key. A repeat delivery is a no-op with the audit
  event `duplicate_delivery_ignored` and no LLM call.
  `test_same_webhook_delivered_twice_writes_one_ledger_row`,
  `test_folder_watch_ingests_once_and_ignores_redrops`.
- **n8n:** Google Sheets has no unique constraint, but it orders appended rows. A new delivery
  appends a claim row (claim key = the key plus the state it was read in) to `n8n_claims`,
  reads the tab back, and goes on only if the first claim younger than 60 s is its own. Two
  concurrent executions of one message (a provider retry, two workers) both see the same first
  row, so exactly one proceeds and the other answers `duplicate`. Two copies of one attachment
  in a request are duplicates before any claim.
  `test_two_concurrent_executions_of_one_delivery_let_exactly_one_proceed`,
  `test_copies_in_one_request_and_live_rows_are_duplicates_and_stale_rows_reopen`,
  `test_a_stale_claim_of_a_dead_execution_does_not_block_a_new_one`.
- **n8n, answered after the claim:** the webhook gets its 202 only after the delivery is
  recorded as `received`. If n8n stops after that, a re-send reopens the delivery once the
  `received` row is 15 minutes old, as it does for a `dead_letter` one.
  `test_intake_answers_after_the_claim_and_stores_no_successful_run`.

## Crash recovery

- **Atomic steps:** each step ends in one SQLite transaction that writes the new status and its
  audit row. After a crash, `resume` (also run every 30 s by `serve`) continues from the last
  committed status. An invoice that reached `extracted` is never sent to the LLM again.
  `test_crash_during_llm_call_resumes_from_received`,
  `test_fresh_llm_is_unused_for_already_extracted_invoice`.
- **One ledger row per key:** the idempotency key is looked up in the ledger inside every
  append attempt, retries included. A crash after the append, or a Sheets append that
  committed and then timed out or returned a 5xx, leaves one row, and the audit records
  `already_in_ledger`. The same holds for `rejected` rows.
  `test_crash_after_ledger_write_never_double_posts`,
  `test_crash_after_rejected_row_append_leaves_one_row`,
  `test_a_posted_row_that_committed_before_a_5xx_is_not_written_again`,
  `test_a_rejected_row_that_committed_before_a_5xx_is_not_written_again` (a ledger fake with no
  UNIQUE key that commits and then raises).
- **Fenced leases:** a worker takes a 600 s lease with a random token before running an
  invoice and renews it before every step. Every transition commits only under the expected
  status and while that token holds an unexpired lease; `release` clears only its own lease.
  A worker that stalled past its lease (and lost the invoice to another) commits nothing and
  leaves the new owner's lease alone.
  `test_lease_of_a_dead_worker_expires`,
  `test_release_with_a_stale_token_keeps_the_new_owners_lease`,
  `test_a_worker_that_lost_its_lease_cannot_commit`,
  `test_the_lease_is_renewed_before_every_step`.
- **Approval card after the commit:** `awaiting_approval` is committed before the card is sent,
  so a press can never find the invoice still `validated` or `failed`. A failed send keeps it
  waiting without a card; `resume` sends it with the run backoff, and a permanent error
  dead-letters it. A send that reached Telegram but failed afterwards can produce a second
  card; a decision is applied once from either card.
  `test_the_card_is_sent_only_after_awaiting_approval_is_committed`,
  `test_a_failed_card_send_is_retried_by_resume_without_leaving_awaiting`,
  `test_a_permanent_card_error_dead_letters_the_invoice`.
- **n8n:** the intake looks up the ledger before appending and routes an existing row to
  `already_in_ledger`, which writes nothing. A ledger append is never retried inside a run
  (the Sheets nodes that read, update or claim retry 3 times); its retry is a later run that
  looks the key up first. `test_sheet_calls_retry_except_ledger_appends`.

## Retries and dead letters

| Layer | Code-first | n8n |
|---|---|---|
| One call (LLM, Sheets, Telegram) | 3 tries; wait base × 2^(n−1), capped at 30 s, ±25% jitter | 3 tries per node (guard 3 s apart, Telegram and Sheets 2 s apart); ledger appends once |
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

## Approvals applied once

- Only an invoice still `awaiting_approval` is decided. A second press, a press on an old card
  or a press after a manual decision is answered and audited as `decision_ignored`.
  `test_reject_is_terminal_and_recorded_once_as_rejected`.
- `resend-approval <id>` sends a fresh card for a waiting invoice; a decision from either card
  is applied once. `test_resend_approval_sends_a_fresh_card_for_a_waiting_invoice_only`.
- Presses are accepted only from the configured chat and, with `APPROVER_USER_IDS` set, only
  from those Telegram users (`from.id`), in both builds.
  `test_poll_applies_only_callbacks_from_the_approver_chat`,
  `test_only_listed_approvers_can_decide` (one per build).
- **Shared bot:** each poller owns its presses and never confirms the other build's (see
  [architecture](architecture.md#why-approvals-are-polled)). The code-first poller records an
  applied press by `update_id` before it is handled, so a press that crashes the handler is not
  applied again.
  `test_code_first_poll_never_confirms_a_pending_n8n_press`,
  `test_both_builds_share_one_bot_without_losing_a_press` (runs the real n8n Code nodes and the
  code-first poller on one fake queue).
- **Overlapping polls, code-first:** when another `getUpdates` call overlaps a long poll,
  Telegram ends it with HTTP 409. Nothing was confirmed, so both `serve` and `poll-approvals`
  log it and poll again after 5 s.
  `test_poll_approvals_loop_retries_after_a_409_and_applies_the_press`.
- **Overlapping polls, n8n:** the schedule does not wait for a slow run, and static data is
  saved only at the end of a run, so it cannot serve as a lock. Each decision therefore
  appends a claim row (`decision:<key>`) and reads the tab back; only the first fresh claim's
  run writes, and the other run leaves the press uncommitted for the next tick.
  `test_overlapping_poll_runs_apply_a_press_once`.
- **n8n, committed after the writes:** a press is added to the poller's `handled` set and its
  offset moved past it only by the Save poll state node, after its Sheets writes. A press
  whose write failed is polled again on the next tick, whether or not n8n saved the failed
  run's static data.
  `test_a_press_whose_writes_failed_is_polled_again_not_lost`,
  `test_save_commits_only_the_presses_of_its_own_branch`,
  `test_poll_state_is_saved_only_after_the_decision_writes`.
- **n8n, the ledger decides:** if a crash left a ledger row for the key (say `rejected`) while
  the delivery still says `awaiting_approval`, a later press records the ledger row's status,
  never the press. `test_a_press_never_contradicts_the_ledger_row_a_crash_left_behind`.
- **Quiet weeks:** update ids below the saved offset are applied.
  `test_updates_numbered_below_the_saved_offset_are_still_applied`,
  `test_presses_numbered_below_the_saved_offset_are_still_applied`.

## Known gaps

- A press is lost if no poller of its build runs within about 150 s (per the Bot API server
  source, not measured); `resend-approval` is the recovery.
- One `getUpdates` call returns at most 100 updates. More than 100 queued presses of the other
  build would hide newer ones.
- The two builds see each other's ledger rows but not each other's in-flight state; run one
  build per inbox.
- n8n claim rows accumulate in `n8n_claims`; rows older than a day can be deleted.
- No OCR: image-only PDFs are dead-lettered by design.
