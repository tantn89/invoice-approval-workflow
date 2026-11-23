# Architecture

Two builds of one workflow share three external pieces: the LLM proxy, the Google Sheet ledger
and the Telegram bot. Each build keeps its own state. Everything listens on 127.0.0.1 only.

## Shared pieces

| Piece | Role | How each build reaches it |
|---|---|---|
| `llm-api-guard` | loopback allowlisting proxy: `gpt-4.1-mini` on `/v1/chat/completions` only, no tools; it injects the provider key | code-first: local token from a 600 file; n8n: Header Auth credential |
| Google Sheet, tab `ledger` | one row per decided invoice, columns A..P, `source` = `code-first` or `n8n` | code-first: Sheets v4 REST with a service account; n8n: Google Sheets node with the same account |
| Telegram bot | approval cards with inline Approve / Reject; presses are read with `getUpdates` | code-first: callback data `approve:<id>`; n8n: `n8n:<action>:<16 hex>` |

Both builds see every ledger row, so the duplicate check (same vendor and invoice number,
ignoring `rejected` rows) works across builds once a row is written. Each build sees only its
own in-flight state, though, so two near-simultaneous copies of one invoice sent to both
builds could both post: the builds are alternatives, not meant to take the same inbox at once.
The n8n build also writes three private tabs: `n8n_processed` (idempotency and pending
approvals), `n8n_claims` (append-only claim rows) and `n8n_dead_letter`.

## Code-first build (`src/invoice_workflow/`)

| Module | Role |
|---|---|
| `webhook_api.py` | FastAPI `POST /webhooks/email` (base64 PDF; size cap, `%PDF` check), `GET /invoices/{id}`, `/healthz`; `X-Webhook-Token` on every endpoint but `/healthz`, a `Host` allowlist and a request body cap |
| `folder_watch_intake.py` | watched-folder intake; message id `folder:<name>`; moves files to `processed/` or `rejected/` |
| `pdf_text_extraction.py` | pypdf text layer; no text is a permanent error (no OCR) |
| `llm_invoice_extractor.py` | OpenAI-compatible client to the guard: JSON mode, temperature 0, PDF text fenced as untrusted data with fence tags escaped |
| `invoice_schemas.py` | pydantic `InvoiceExtraction`: `extra=forbid`, Decimal money, ISO currency |
| `evidence_grounding.py` | every extracted value must appear in the PDF text in a usual print format; a no-break-space-grouped number is one number |
| `validation_rules.py`, `approval_routing.py` | arithmetic, dates, duplicates, known vendors bound to their tax id, instruction-like text, per-currency limits; route and reasons |
| `invoice_pipeline.py`, `approval_decisions.py` | step runner, retries, `failed` / `dead_letter`, ledger writes looked up before every append attempt, card sent after the commit, human decisions |
| `invoice_state_store.py`, `sqlite_schema.py` | SQLite state, audit log, fenced leases (token, renewal, guarded transitions), key-value poll state |
| `adapters/` | `Ledger`, `Approver` and `LlmClient` ports; Google Sheets and Telegram adapters; local fakes used when credentials are absent |
| `cli.py` | `serve`, `watch-folder`, `resume`, `poll-approvals`, `resend-approval`, `decide`, `show`, `check-adapters` |

`serve` binds to loopback, refuses to start without `WEBHOOK_TOKEN`, runs the webhook and
starts two background threads: `resume` every 30 s (runnable invoices, owed approval cards,
unwritten rejected rows), and the approval long-poll.

## n8n build (`n8n/`)

Four workflows from native nodes on n8n 2.48.8, run as a systemd user unit on 127.0.0.1:5678.
The node-by-node description is in [`n8n/README.md`](../n8n/README.md).

| Workflow | Trigger | Job |
|---|---|---|
| Invoice intake | Webhook `POST /webhook/invoice-intake` | decode, idempotency, claim, answer 202, PDF text, guard call, schema and grounding, validation and routing, ledger row or approval card |
| Approval poller | Schedule, every 20 s | `getUpdates`, claim and apply decisions, append the decided row, commit the offset, close the card |
| Error handler | Error Trigger | dead-letter record with secrets scrubbed; marks the claimed delivery `dead_letter` |
| Folder intake | Local File Trigger | turns a dropped PDF into a webhook delivery |

The Code node sources live in [`n8n/code/`](../n8n/code). They are ports of the Python schema,
grounding, validation and routing, with amounts in BigInt fixed point. The thresholds,
tolerance, age limit, timezone and approver ids are not copied: `invoice-n8n
write-runtime-vars` writes them from the Python settings into the n8n environment, and the
Code nodes read them from `$env`. A builder assembles the workflows from the sources,
`invoice-n8n import-workflows` imports them (keeping the poller's offset), n8n exports them,
and a test checks that the exported Code equals the sources.

## Why approvals are polled

The services have no public URL. Telegram can only push button presses to an HTTPS webhook it
can reach, so the n8n Telegram Trigger and `sendAndWait` cannot be used. Both builds call
`getUpdates` instead: code-first as a 30 s long-poll, n8n every 20 s with `timeout=0`.

One bot means one update queue, and a `getUpdates` call with offset N deletes every update
below N for every caller. Each poller therefore owns a disjoint set of presses (by callback
prefix) and advances its offset only over a contiguous run of its own updates. The other
build's press stays queued for its owner. Presses of ours that sit behind it are remembered by
`update_id` (code-first: SQLite `kv`; n8n: workflow static data), so each is applied once.

An unconfirmed `callback_query` expires about 150 s after the press, per the Bot API server
source (`add_update(UpdateType::CallbackQuery, …, 150, …)`); this was not measured. A press is
only applied if its build's poller runs within that window. The same expiry means a stuck
offset cannot block the other build for long.

After a week without updates Telegram may number new updates below the saved offset. Both
pollers take the ids `getUpdates` returns, so the offset can move down; if the server stopped
returning such updates, the saved offset (code-first `kv` entry, n8n static data) would have
to be reset by hand.

## Secrets

- Tokens and the service-account path come from the environment or a chmod-600 env file; the
  app refuses a group-readable file.
- The Telegram token is part of every request URL, so adapter errors carry the exception type
  only, and httpx request logging is muted.
- n8n credentials are imported from the same 600 settings through a temporary 600 file. The
  exported workflows reference credentials by id and name only, and a test fails if a secret,
  e-mail address or spreadsheet id appears in them.
- The intake workflow does not store successful executions: their data would hold the
  `X-Webhook-Token` header and the PDF. Failed executions are stored for the dead-letter trail
  and pruned after 7 days.
- The n8n poller reads the bot token from the process environment
  (`N8N_BLOCK_ENV_ACCESS_IN_NODE=false`), so any Code node could read it too; the instance is
  loopback-only and runs only these workflows.
- Approvals: only presses from the configured chat count, and with `APPROVER_USER_IDS` set,
  only from those Telegram users.
