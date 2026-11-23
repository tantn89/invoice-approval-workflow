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
ignoring `rejected` rows) works across builds. The n8n build also writes two private tabs:
`n8n_processed` (idempotency and pending approvals) and `n8n_dead_letter`.

## Code-first build (`src/invoice_workflow/`)

| Module | Role |
|---|---|
| `webhook_api.py` | FastAPI `POST /webhooks/email` (base64 PDF; size cap, `%PDF` check, optional `X-Webhook-Token`), `GET /invoices/{id}`, `/healthz` |
| `folder_watch_intake.py` | watched-folder intake; message id `folder:<name>`; moves files to `processed/` or `rejected/` |
| `pdf_text_extraction.py` | pypdf text layer; no text is a permanent error (no OCR) |
| `llm_invoice_extractor.py` | OpenAI-compatible client to the guard: JSON mode, temperature 0, PDF text fenced as untrusted data |
| `invoice_schemas.py` | pydantic `InvoiceExtraction`: `extra=forbid`, Decimal money, ISO currency |
| `evidence_grounding.py` | every extracted value must appear in the PDF text in a usual print format |
| `validation_rules.py`, `approval_routing.py` | arithmetic, dates, duplicates, known vendors, per-currency limits; route and reasons |
| `invoice_pipeline.py`, `approval_decisions.py` | step runner, retries, `failed` / `dead_letter`, exactly-once ledger writes, human decisions |
| `invoice_state_store.py`, `sqlite_schema.py` | SQLite state, audit log, leases, key-value poll state |
| `adapters/` | `Ledger`, `Approver` and `LlmClient` ports; Google Sheets and Telegram adapters; local fakes used when credentials are absent |
| `cli.py` | `serve`, `watch-folder`, `resume`, `poll-approvals`, `resend-approval`, `decide`, `show`, `check-adapters` |

`serve` binds to loopback, runs the webhook and starts two background threads: `resume` every
30 s, and the approval long-poll.

## n8n build (`n8n/`)

Four workflows from native nodes on n8n 2.48.8, run as a systemd user unit on 127.0.0.1:5678.
The node-by-node description is in [`n8n/README.md`](../n8n/README.md).

| Workflow | Trigger | Job |
|---|---|---|
| Invoice intake | Webhook `POST /webhook/invoice-intake` | decode, idempotency, PDF text, guard call, schema and grounding, validation and routing, ledger row or approval card |
| Approval poller | Schedule, every 20 s | `getUpdates`, apply decisions, append the decided row, close the card |
| Error handler | Error Trigger | dead-letter record with secrets scrubbed; marks the claimed delivery `dead_letter` |
| Folder intake | Local File Trigger | turns a dropped PDF into a webhook delivery |

The Code node sources live in [`n8n/code/`](../n8n/code). They are ports of the Python schema,
grounding, validation and routing, with amounts in BigInt fixed point. A builder assembles the
workflows from them, n8n imports and exports them, and a test checks that the exported Code
equals the sources.

## Why approvals are polled

The services have no public URL. Telegram can only push button presses to an HTTPS webhook it
can reach, so the n8n Telegram Trigger and `sendAndWait` cannot be used. Both builds call
`getUpdates` instead: code-first as a 30 s long-poll, n8n every 20 s with `timeout=0`.

One bot means one update queue, and a `getUpdates` call with offset N deletes every update
below N for every caller. Each poller therefore owns a disjoint set of presses (by callback
prefix) and advances its offset only over a contiguous run of its own updates. The other
build's press stays queued for its owner. Presses of ours that sit behind it are remembered by
`update_id` (code-first: SQLite `kv`; n8n: workflow static data), so each is applied once.

Telegram drops an unconfirmed `callback_query` about 150 s after the press (Bot API server
source, `add_update(UpdateType::CallbackQuery, …, 150, …)`). A press is only applied if its
build's poller runs within that window. The same expiry means a stuck offset cannot block the
other build for long.

## Secrets

- Tokens and the service-account path come from the environment or a chmod-600 env file; the
  app refuses a group-readable file.
- The Telegram token is part of every request URL, so adapter errors carry the exception type
  only, and httpx request logging is muted.
- n8n credentials are imported from the same 600 settings through a temporary 600 file. The
  exported workflows reference credentials by id and name only, and a test fails if a secret,
  e-mail address or spreadsheet id appears in them.
