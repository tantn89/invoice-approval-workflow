# invoice-approval-workflow

Supplier-invoice intake with LLM extraction, rule-based validation and human approval:

email/PDF → text → LLM extraction (schema-checked, every value grounded in the PDF text) →
validation rules → auto-approve or Telegram Approve/Reject → ledger row in Google Sheets →
audit log. The state lives in SQLite, so the workflow survives crashes and duplicate deliveries.

There are two builds of the same flow:
- **Code-first:** this Python package.
- **n8n:** native n8n nodes on a loopback-only, self-hosted n8n. It writes to the same
  Sheet ledger, uses the same Telegram bot and calls the same LLM guard. Setup, the
  approval-polling design and its live run are in [`n8n/README.md`](n8n/README.md).

![n8n intake workflow](docs/media/n8n-canvas.png)

## Run

```bash
python -m venv .venv && .venv/bin/pip install -e ".[dev]"
invoice-workflow serve                  # 127.0.0.1:8765, webhook + background workers
invoice-workflow watch-folder inbox/    # folder-watch intake
invoice-workflow resume                 # re-run runnable / due failed invoices
invoice-workflow poll-approvals         # apply Telegram button presses (also part of serve)
invoice-workflow resend-approval 12     # fresh approval card for an invoice still waiting
invoice-workflow decide 12 approve      # manual decision (fake approver mode)
invoice-workflow show 12                # status + audit trail
invoice-workflow check-adapters         # live TEST check of Sheets and Telegram
pytest && ruff check . && mypy
```

`POST /webhooks/email` takes
`{"message_id", "from", "subject", "attachments": [{"filename", "content_type", "content_base64"}]}`.

## Configuration

The app reads environment variables, plus the optional `~/.config/invoice-workflow/app.env` file.
That file must be chmod 600; set `INVOICE_WORKFLOW_ENV_FILE` to use another path.

| Variable | Default | Purpose |
|---|---|---|
| `LLM_BASE_URL` | `http://127.0.0.1:18431/v1` | OpenAI-compatible endpoint (llm-api-guard) |
| `LLM_API_TOKEN` / `LLM_API_TOKEN_FILE` | `~/.config/llm-api-guard/local-token` | guard caller token |
| `LLM_MODEL` | `gpt-4.1-mini` | extraction model |
| `AUTO_APPROVE_THRESHOLD` | `1000` | clean invoices strictly below this total are auto-approved |
| `AUTO_APPROVE_THRESHOLDS` | `VND=25000000` | per-currency overrides, e.g. `VND=25000000,JPY=150000` |
| `TELEGRAM_BOT_TOKEN`, `TELEGRAM_CHAT_ID` | unset | approver; without them a local queue approver is used |
| `GOOGLE_SHEET_ID`, `GOOGLE_SERVICE_ACCOUNT_FILE` | unset | ledger; without them a local SQLite ledger is used |
| `WEBHOOK_TOKEN` | unset | required `X-Webhook-Token` header when set |
| `INVOICE_DB_PATH` | `state/invoices.db` | SQLite state |
| `KNOWN_VENDORS_FILE` | `config/known-vendors.json` | known-vendor list |

## Ledger

One row per decided invoice in the `ledger` tab, columns A..P: `posted_at, idempotency_key,
invoice_id, vendor_name, vendor_tax_id, invoice_number, invoice_date, due_date, currency,
subtotal, tax, total, decided_by, line_count, status, source`.

- `status` is `posted` for approved invoices and `rejected` for human rejections, so the
  ledger is the full audit trail. `decided_by` is `auto` or the reviewer.
- `source` names the build that wrote the row: `code-first` or `n8n`. Both builds share the
  ledger, so the duplicate check sees invoices from either build.
- Duplicate detection (same vendor and invoice number) ignores `rejected` rows. A repeat
  delivery of the same message is still caught by its idempotency key.
- Rows are written exactly once: the idempotency key is looked up before each append, and a
  rejected row that a crash or outage left unwritten is retried by `resume`.
- Only the tab name of `GOOGLE_SHEET_RANGE` is used; the columns always follow the list above.
  `check-adapters` and `invoice-eval demo-live` rewrite the header row when it differs.

## Telegram approvals

- **Run the poller while approvers press:** Telegram drops an unconfirmed button press
  (`callback_query`) about 150 s after the press. Keep `serve` (or `poll-approvals` without
  `--once`) running while cards are pending. A press made while no poller ran is lost; use
  `resend-approval <id>` to send a fresh card and press again. The old card keeps working, and
  a decision is applied once whichever card it comes from.
- **Shared with the n8n build:** both builds use the same bot, and Telegram has one update
  queue per bot: a `getUpdates` call with offset N deletes every update below N for every
  poller. So each poller owns its own presses (n8n cards carry the `n8n:` prefix; code-first
  owns every other press) and moves its offset only over a contiguous run of its own updates.
  A press of the other build is left in the queue, unanswered; presses of ours behind it are
  remembered by `update_id` in the `kv` table, so each is applied once. Neither build can
  delete the other's presses, in either order or with both running.
- **`check-adapters`** keeps its own offset and owns only presses on its TEST card, so it
  never consumes a real press.

## Evaluation

The numbers come from a seeded synthetic dataset, so the ground truth is exact. They run
through the real pipeline: pypdf text, the guard-backed `gpt-4.1-mini`, grounding,
validation, routing and the state machine. The run uses a throwaway DB, the local ledger and
the queue approver, so the Sheet and Telegram are not touched.

```bash
pip install -e ".[eval]"                   # fpdf2 (+ Pillow for the scanned page)
invoice-eval generate --out dataset        # 40 PDFs + dataset/ground-truth.json (seed 20261123)
invoice-eval run --passes 2 --run-id NAME  # writes results/NAME/pass-N.json + summary
invoice-eval summarize results/NAME        # recompute summary.json / summary.md offline
invoice-eval demo-live                     # 3 invoices through the real Sheet + Telegram
```

The generated PDFs are git-ignored; the same seed gives byte-identical files on Windows and
Linux. [`samples/`](samples) has six of them: a scanned page (inv-001), a letter (002), a
table (005), a German layout (008), a two-column header in VND (009) and the noisy copy (040).

**Dataset (seed 20261123, as of 2026-11-23):**
- 40 invoices from 8 known and 2 unknown fictitious vendors, in USD, EUR, GBP and VND.
- Five layouts: table, letter, two-column header, totals on top, and German/French
  "european" labels.
- Three number styles: `1,234.56`, `1.234,56` and `1.234.000`.
- Six date styles, 1–12 line items, and tax rates 0, 5, 7, 8, 8.25, 19 and 20%.
- 16 labelled traps, each with the outcome it must produce:

| Trap | Count | Expected outcome |
|---|---|---|
| line items do not add up to the subtotal | 2 | `line_sum_mismatch` |
| subtotal + tax ≠ total | 2 | `total_mismatch` |
| due date before the invoice date | 2 | `due_before_invoice` |
| same vendor and number as an earlier invoice | 2 | `possible_duplicate` |
| unknown vendor | 3 | `unknown_vendor` |
| total at or above the threshold | 4 | `amount_over_threshold` |
| image-only "scanned" page | 1 | dead letter: no text layer |

There is also one clean "noisy" copy: a rotated watermark, a printed-copy header and
boilerplate with distractor amounts.

**Results** for `gpt-4.1-mini` through llm-api-guard on 2026-11-23: two passes over the same
PDFs, each on a fresh DB. Full tables are in
[`results/20261123-gpt-4.1-mini/summary.md`](results/20261123-gpt-4.1-mini/summary.md).

| Metric | Pass 1 | Pass 2 |
|---|---|---|
| Document-level all fields correct (39 text PDFs) | 97.4% (38/39) | 97.4% (38/39) |
| Field accuracy: vendor, number, dates, currency, tax id, tax | 100% | 100% |
| Field accuracy: subtotal, total, line items | 97.4% | 97.4% |
| Traps caught (expected reason present) | 16/16 | 16/16 |
| Routed to a human: precision / recall | 94.1% / 100% | 94.1% / 100% |
| Auto-approved / to a human | 57.5% / 42.5% | 57.5% / 42.5% |
| Duplicates flagged / false duplicate flags | 2/2 / 0 | 2/2 / 0 |
| LLM time per invoice, p50 / p95 (s) | 4.11 / 6.71 | 3.90 / 6.66 |
| Total pipeline time per invoice, p50 / p95 (s) | 4.12 / 6.72 | 3.92 / 6.67 |
| Tokens per invoice (mean) | 743 | 747 |
| Cost per invoice at list price | $0.00063 | $0.00064 |

- **The one miss** was a VND invoice whose amounts were printed as `4.474.800`. The model read
  them as `4474.8`. Grounding flagged all 12 changed values (`value_not_in_pdf`), so the
  invoice went to a human instead of being auto-approved; that is the single false positive.
- **Stability:** the two passes gave identical values, routing and reasons on all 40 invoices.
  One raw output differed in formatting only (`0.0` vs `0`).
- **Re-delivery:** sending the same message again created no invoice and made no LLM call.
- **Latency:** nearly all pipeline time is the LLM call. The guard logged the same
  distribution (p50 3.9 s, p95 6.7 s, max 12.6 s).

## License

MIT
