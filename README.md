# invoice-approval-workflow

Supplier-invoice intake with LLM extraction, rule-based validation and human approval:

email/PDF → text → LLM extraction (schema-checked, every value grounded in the PDF text) →
validation rules → auto-approve or Telegram Approve/Reject → ledger row in Google Sheets →
audit log. The state lives in SQLite, so the workflow survives crashes and duplicate deliveries.

> Work in progress: code-first build. The evaluation set, numbers and the n8n twin come next.

## Run

```bash
python -m venv .venv && .venv/bin/pip install -e ".[dev]"
invoice-workflow serve                  # 127.0.0.1:8765, webhook + background workers
invoice-workflow watch-folder inbox/    # folder-watch intake
invoice-workflow resume                 # re-run runnable / due failed invoices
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
| `TELEGRAM_BOT_TOKEN`, `TELEGRAM_CHAT_ID` | unset | approver; without them a local queue approver is used |
| `GOOGLE_SHEET_ID`, `GOOGLE_SERVICE_ACCOUNT_FILE` | unset | ledger; without them a local SQLite ledger is used |
| `WEBHOOK_TOKEN` | unset | required `X-Webhook-Token` header when set |
| `INVOICE_DB_PATH` | `state/invoices.db` | SQLite state |
| `KNOWN_VENDORS_FILE` | `config/known-vendors.json` | known-vendor list |

## License

MIT
