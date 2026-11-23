# n8n build of the invoice approval workflow

This is the same supplier-invoice flow as the code-first Python build, rebuilt from native n8n
nodes. It runs on a self-hosted n8n 2.48.8 that listens on loopback only. It shares the
Google Sheet ledger, the Telegram bot and the LLM guard with the code-first build.

![Intake workflow canvas](../docs/media/n8n-canvas.png)

The [approval poller canvas](../docs/media/n8n-canvas-poller.png) has its own screenshot.

## Workflows (`workflows/`, exported by n8n)

| Workflow | Id | Trigger | Job |
|---|---|---|---|
| Invoice intake (n8n) | `InvoiceIntake001` | Webhook `POST /webhook/invoice-intake` | extraction, checks, routing, ledger row or approval card |
| Invoice approval poller (n8n) | `InvoicePoller001` | Schedule, every 20 s | reads Telegram button presses and applies the decisions |
| Invoice error handler (n8n) | `InvoiceErrors001` | Error Trigger | dead-letter record for any failed execution |
| Invoice folder intake (n8n) | `InvoiceFolder001` | Local File Trigger | turns a PDF dropped in the inbox into a webhook delivery |

**Intake nodes, in order:**
1. **Email webhook** (header auth `X-Webhook-Token`). It takes the same payload as the
   code-first `POST /webhooks/email`: `{"message_id", "from", "subject", "attachments":
   [{"filename", "content_type", "content_base64"}]}`.
2. **Decode email payload** (Code). Checks the size, base64 and `%PDF` header, and computes
   the idempotency key sha256(message id + "\n" + sha256(pdf)).
3. **Payload valid?** (IF). A bad payload goes to **Reject payload** (Respond to Webhook,
   422/413).
4. **Read deliveries** (Google Sheets, tab `n8n_processed`), then **Check delivery** (Code).
   A key that was seen before is a duplicate delivery, and so is a second copy of an
   attachment in the same request. A `dead_letter` row, or a `received` row older than
   15 minutes (an execution that died), may run again. Each new delivery gets a claim key:
   the idempotency key plus the state it was read in.
5. **Has new delivery?** (IF). If every delivery is a duplicate, the flow goes straight to the
   acknowledgement, with no LLM call and no write.
6. **Delivery claim row** (Code), **Append claims** (Sheets append to `n8n_claims`), **Read
   claims** (Sheets), then **Confirm claim** (Code). Sheets has no unique constraint but keeps
   appended rows in order, so the first claim row younger than 60 s for a claim key wins.
   Concurrent executions of one message all read the same first row: exactly one goes on, and
   the others answer `duplicate`.
7. **Claimed?** (IF), **Extract PDF text** (Extract From File, PDF), then **Claim row** (Code)
   and **Claim delivery** (Sheets append-or-update in `n8n_processed`): the delivery is
   recorded with status `received` and the execution id.
8. **Acknowledge delivery** (Respond to Webhook, 202 with the key and a `duplicate` flag). It
   answers only after the claim is recorded, so a crash after the answer leaves a `received`
   row that a re-send reopens once it is stale. **Proceed?** (IF) then lets only the claimed
   deliveries go on.
9. **Build LLM request** (Code). It uses the code-first prompt: JSON mode, temperature 0,
   the PDF text fenced as untrusted data, with `<document>` tags inside it escaped. A PDF
   without a text layer throws, which dead-letters it.
10. **Guard chat completion** (HTTP Request, `http://127.0.0.1:18431/v1/chat/completions`,
    bearer credential, 3 tries with 3 s waits).
11. **Schema and grounding check** (Code). This ports `InvoiceExtraction`: extra keys are
    forbidden, money has 2 decimals, quantity has 4. It also ports `ground_extraction`
    (every value must appear in the PDF text in a usual print format; a number grouped with
    no-break spaces is one number) and `find_instruction_text` (the same patterns; a test
    compares them).
12. **Read ledger** (Sheets, tab `ledger`), then **Restore extractions** (Code).
13. **Validate and route** (Code). This ports `validate_invoice` and `route_invoice`:
    - grounding;
    - line amounts and the line sum against the subtotal;
    - subtotal + tax = total, within `AMOUNT_TOLERANCE`;
    - dates, within `MAX_INVOICE_AGE_DAYS`;
    - duplicates against the shared ledger and open n8n deliveries;
    - known vendors, each bound to its tax id (`vendor_tax_id_mismatch`);
    - instruction-like text in the PDF (`instructions_in_document`);
    - thresholds per currency (`AUTO_APPROVE_THRESHOLD`, `AUTO_APPROVE_THRESHOLDS`).

    The rule settings come from the n8n environment, which `invoice-n8n write-runtime-vars`
    writes from the same settings as the Python build (defaults: 1000, VND 25,000,000, 0.02,
    365 days). Amounts use exact BigInt fixed-point arithmetic, never floats.
14. **Route** (Switch) has three outputs:
    - `auto_approve`: **Ledger row**, then **Append ledger row** (Sheets, `status=posted`,
      `decided_by=auto`, `source=n8n`).
    - `needs_approval`: **Send approval card** (Telegram, inline Approve/Reject buttons with
      `callback_data` `n8n:approve:<id>` / `n8n:reject:<id>`).
    - `already_in_ledger`: the ledger row for this key was written before a crash, so nothing
      new is written.
15. **Outcome row** (Code), then **Record outcome** (Sheets update in `n8n_processed`). This
    records the status, reasons, the Telegram message id and the ledger row that the poller
    will need.

**Approval poller nodes:**
1. **Every 20 seconds** (Schedule).
2. **Poll settings** (Set: chat id and `APPROVER_USER_IDS` from the environment).
3. **Poll state** (Code: offset from workflow static data).
4. **Get updates** (HTTP Request to Telegram `getUpdates`).
5. **Pick n8n decisions** (Code). A press from a user outside `APPROVER_USER_IDS` is flagged.
   Nothing about a press is committed here: updates that need no write (another chat,
   malformed data) are, and so is a tick without presses.
6. **Read deliveries** and **Read ledger** (Sheets).
7. **Apply decision** (Code). The ledger is the authority: if a row for the key exists (a
   crash between the ledger append and the status record), the delivery gets that row's
   status, even if it contradicts the press.
8. **Decision claim row**, **Append decision claims**, **Read decision claims**, then
   **Confirm decision** (Code). Overlapping poll runs both claim `decision:<key>`; only the
   first fresh claim's run acts, and the other leaves the press for the next tick (`defer`).
9. **Action** (Switch) has three outputs (a `defer` item matches none):
   - `write`: **Decided ledger row**, then **Append decided row**.
   - `record`: the ledger row already exists, so only its status is recorded.
   - `reply`: the press was a duplicate, late, unknown or from a non-approver, so the
     approver only gets an answer.
10. **Decision outcome row**, then **Record decision** (Sheets update in `n8n_processed`).
11. **Card reply** (Code), then **Save poll state** (Code): only now, after the writes, is
    the press added to `handled` and the offset moved past it. A press whose write failed is
    polled again on the next tick.
12. **Answer button** (Telegram `answerCallbackQuery`) and **Close card** (Telegram
    `editMessageText`: the outcome is appended to the card and the buttons are removed).

Every Sheets node retries 3 times, except the two ledger appends: a write that committed
before an error would be written twice. Their retry is the next run, which finds the key in
the ledger first.

**Error handler nodes:**
1. **On workflow error** (Error Trigger).
2. **Read deliveries**.
3. **Dead-letter record** (Code). Bot tokens and bearer values are scrubbed from the error
   text.
4. **Append dead letter** (Sheets `n8n_dead_letter`).
5. **Delivery claimed?** (IF), then **Mark delivery dead-lettered** (the claimed row is found
   by execution id and gets `status=dead_letter`).

Sending the same message again retries a dead-lettered delivery. Any other repeated key is a
no-op.

## Why approvals are polled

The instance has no public URL: it binds to 127.0.0.1, and nothing is tunnelled or exposed.
Telegram can only deliver button presses to an HTTPS webhook it can reach. So the Telegram
Trigger and the `sendAndWait` operation, which both register webhooks, cannot work here.
Instead, the poller calls `getUpdates` every 20 s with `timeout=0`, and keeps its offset in
the workflow static data.

**The bot is shared with the code-first build,** and that build may have cards pending.
Telegram has one update queue per bot, and a `getUpdates` call with offset N deletes every
update below N for every poller. So both pollers follow the same rule and never consume each
other's presses:
- **Contiguous offset:** each poller's offset only advances over a contiguous run of updates
  it owns. n8n owns callback data `n8n:...`; the code-first poller owns every other press.
  The first press of the other build stops the offset and stays queued for that build.
- **No double apply:** presses that sit behind the other build's press are remembered by
  `update_id` (n8n: static data; code-first: its SQLite `kv` table), so each is applied once.
- **Callback data:** n8n uses `n8n:<action>:<16 hex chars>`, and code-first uses
  `approve:<int>`. Each poller leaves the other's presses unanswered.

**Limits:**
- **Latency:** a decision is applied up to 20 s after the press, plus the run time.
- **150-second window:** per the Bot API server source (not measured), an unconfirmed
  `callback_query` expires about 150 s after the press, whether or not a poller has seen it
  (`add_update(CallbackQuery, …, 150, …)` in tdlib/telegram-bot-api). A code-first press is
  therefore lost unless the
  code-first build is running (`invoice-workflow serve`, or `poll-approvals` without `--once`)
  when the button is pressed; `invoice-workflow resend-approval <id>` sends a fresh card. The
  same expiry also clears a stuck offset, so neither poller can block the other for long.
- **100-update cap:** `getUpdates` returns at most 100 updates. More than 100 queued presses
  of the other build would hide newer ones.
- **409 conflict:** a second long poll terminates a pending one with HTTP 409. The n8n poll
  uses `timeout=0`, but the server raises it to 3 s when the same offset was polled less than
  3 s earlier, so the code-first long poll can get a 409 now and then. `serve` and
  `poll-approvals` log it and poll again after 5 s; no press is lost, because nothing was
  confirmed.
- **Token in the URL:** the Telegram node has no `getUpdates` operation, so the bot token
  reaches that HTTP Request node through the n8n process environment, not a credential
  (`N8N_BLOCK_ENV_ACCESS_IN_NODE=false`, so any Code node on the instance could read it).
  - An HTTP error comes back as a normal response (`neverError`), and a network error
    continues as regular output (`onError: continueRegularOutput`), so the execution does not
    fail and the poll is skipped. That error text can contain the URL, and with it the token;
    it stays out of storage because successful poller executions are not stored
    (`saveDataSuccessExecution: none`).
- **Overlapping runs:** n8n does not stop a schedule run from overlapping the previous one,
  and static data is saved only at the end of a run, so it cannot be a lock. Decisions are
  claimed in `n8n_claims` instead (step 8 above), so a press is applied by one run only.
- **Quiet weeks:** after a week without updates Telegram may number new updates below the
  saved offset; the poller takes the ids it gets, lower ones included.

## Differences from the code-first build

| | code-first | n8n |
|---|---|---|
| State | SQLite (status machine, audit log, fenced leases) | the `n8n_processed` and `n8n_claims` Sheet tabs, plus stored failed executions |
| Idempotency | UNIQUE key in SQLite | key looked up in `n8n_processed`, then an append-only claim in `n8n_claims` (first fresh claim wins) |
| Retries | 3 tries per call; then `failed` runs with 1, 2, 4 min backoff; dead letter after 3 runs | 3 tries per node (guard, Telegram, Sheets reads and updates; not ledger appends); then the execution fails and is dead-lettered; re-send to retry |
| Rule settings | `app.env` / environment | the same values, written into the n8n environment by `invoice-n8n write-runtime-vars` |
| PDF text | pypdf | Extract From File (pdf.js) |
| Ledger columns | A..P, `source=code-first` | A..P, `source=n8n`, `invoice_id=n8n-<id>` |

## Install (a Linux host, no sudo, no Docker)

```bash
# 1. Node 24 (n8n 2.x needs it; the distro Node 22 also links native addons against
#    system libraries). Official build, checksum-verified, into ~/.local/opt/node24.
# 2. Pinned n8n in its own folder. npm 11 blocks dependency install scripts by default;
#    approve only the native modules n8n needs (telemetry such as @scarf/scarf stays off).
mkdir -p ~/projects/n8n && cd ~/projects/n8n
export PATH=$HOME/.local/opt/node24/bin:$PATH
npm install --save-exact n8n@2.48.8
npm install-scripts approve --allow-scripts-pin sqlite3 isolated-vm @parcel/watcher \
  msgpackr-extract protobufjs
npm rebuild sqlite3 isolated-vm @parcel/watcher msgpackr-extract protobufjs
```

[`deploy/n8n-cli.sh`](deploy/n8n-cli.sh) runs this install with the project settings, for
both the service and the CLI:
- data in `~/.n8n-invoice` (the generated encryption key is in `.n8n/config`, chmod 600);
- `127.0.0.1:5678`;
- diagnostics, version checks, templates and personalization off;
- `Asia/Bangkok`;
- `NODE_FUNCTION_ALLOW_BUILTIN=crypto`;
- the Local File Trigger on, Execute Command off;
- file access limited to `~/.n8n-invoice/files`.

## Set up (from `~/projects/invoice-approval-workflow`)

```bash
.venv/bin/pip install -e .
invoice-n8n write-runtime-vars    # ~/.config/invoice-workflow/n8n-runtime.vars (600) from app.env:
                                  #   bot token, chat id, sheet id, rule settings, APPROVER_USER_IDS
invoice-n8n prepare-sheet         # ledger header A..P (+ source backfill), n8n_processed, n8n_claims, n8n_dead_letter
cp n8n/deploy/n8n-invoice.service ~/.config/systemd/user/
systemctl --user daemon-reload && systemctl --user enable --now n8n-invoice.service
invoice-n8n import-credentials    # see below
invoice-n8n import-workflows      # build, import (the poller's saved offset is kept), activate
```

Rerun `write-runtime-vars` and restart the unit after a change to the rule settings in
`app.env`, so both builds keep applying the same thresholds.

**Owner account and API key:** run this from your workstation. The JSON is piped straight into
a local secret store and never printed (here PowerShell SecretManagement; `<host>` and
`<vault>` are yours).

```powershell
$j = (ssh <host> 'cd ~/projects/invoice-approval-workflow && .venv/bin/invoice-n8n bootstrap-owner') -join '' | ConvertFrom-Json
Set-Secret -Vault <vault> -Name invoice-workflow/N8N_OWNER_PASSWORD -Secret $j.owner_password
Set-Secret -Vault <vault> -Name invoice-workflow/N8N_API_KEY -Secret $j.api_key
```

- The owner is `owner@invoice-demo.local`, a placeholder address.
- The API key is also kept on the box in `~/.config/invoice-workflow/n8n-api-key` (600), so
  `activate`, `export` and `live-run` can use it.

**Credentials:** `invoice-n8n import-credentials` reads the values with the app's own
settings loader, which enforces 600 on `app.env`. It writes them to a 600 temp file, runs
`n8n import:credentials`, and deletes the file. n8n encrypts them with the instance key.

| Credential (fixed id) | Type | Holds |
|---|---|---|
| Invoice guard bearer token (`InvGuardBearer01`) | Header Auth | `Authorization: Bearer <guard local token>` |
| Invoice Telegram bot (`InvTelegramBot01`) | Telegram API | bot token |
| Invoice Sheets service account (`InvSheetsSvcAcc1`) | Google Service Account | client e-mail and private key |
| Invoice webhook token (`InvWebhookToken1`) | Header Auth | `X-Webhook-Token`, generated into `~/.config/invoice-workflow/n8n-webhook-token` (600) |

The sheet id, chat id, the bot token for `getUpdates`, the rule settings and
`APPROVER_USER_IDS` come from `n8n-runtime.vars`, which the unit loads as `EnvironmentFile`.
The workflows reference them as `$env.*`.

**Execution data:** successful intake runs are not stored, because their data would hold the
webhook's `X-Webhook-Token` header and the PDF; failed runs are (pruned after 7 days).
`invoice-n8n live-run` reads timings back from stored executions, so for a measured run set
the intake's "Save successful production executions" to Save, then turn it off again and
delete those executions; the command refuses to run otherwise.

## Change and export

- **Author:** the workflows are written in
  [`src/invoice_workflow/n8n_support/n8n_workflow_builder.py`](../src/invoice_workflow/n8n_support/n8n_workflow_builder.py),
  with the Code node sources in [`code/`](code). Running
  `python -m invoice_workflow.n8n_support.n8n_workflow_builder` writes the import files to
  `n8n/import/` (git-ignored).
- **Export:** `invoice-n8n export` runs `n8n export:workflow --all --separate`. It drops the
  instance state (the owner project, the poller offset, the instance id and timestamps) and
  writes `workflows/`.
- **Checks:** credentials appear in an export only as id and name.
  [`tests/test_n8n_workflow_exports.py`](../tests/test_n8n_workflow_exports.py) checks that:
  - the exports use native node types;
  - credentials are referenced by id and name only;
  - no secret, e-mail, spreadsheet id or instance data is embedded;
  - the Code nodes are identical to `code/`;
  - the known vendors and tax ids match `config/known-vendors.json`, the rule defaults match
    the code-first defaults, and the instruction patterns match the Python list;
  - every Sheets node but the ledger appends retries, the webhook answers after the claim,
    and the poller saves its state only after the decision writes.
- **Code node tests:** [`tests/test_n8n_code_nodes.py`](../tests/test_n8n_code_nodes.py) and
  [`tests/test_n8n_claims_decisions_and_poll_commit.py`](../tests/test_n8n_claims_decisions_and_poll_commit.py)
  run the Code nodes under Node.js with fake n8n globals. They cover the poller offset and its
  commit after the writes, delivery and decision claims, decisions that follow the ledger,
  the approver allowlist, env-driven rules, tax-id binding, instruction text, the escaped
  fence, validation, routing, schema and grounding. One test runs the n8n poller and the
  code-first poller against one fake bot queue with Telegram's confirm rule, and checks that
  neither deletes a press of the other build.

## Live run (2026-11-23, `invoice-n8n live-run`)

The record is
[`results/n8n-live-20261123.json`](../results/n8n-live-20261123.json). It ran the seeded
dataset (seed 20261123) with `gpt-4.1-mini` through the guard.

| Doc | Role | Channel | Route (expected) | Reasons | Fields | Exec s | LLM s | Tokens in/out |
|---|---|---|---|---|---|---|---|---|
| inv-005 | auto-approve | webhook | auto_approve ✓ | – | 10/10 | 12.6 | 3.0 | 370 / 128 |
| inv-010 | auto-approve | webhook | auto_approve ✓ | – | 10/10 | 13.7 | 4.5 | 474 / 336 |
| inv-008 | auto-approve | folder | auto_approve ✓ | – | 10/10 | 12.2 | 2.8 | 425 / 138 |
| inv-003 | over threshold | webhook | needs_approval ✓ | amount_over_threshold | 10/10 | 15.3 | 7.6 | 511 / 429 |
| inv-039 | duplicate of inv-005 | webhook | needs_approval ✓ | possible_duplicate | 10/10 | 9.9 | 2.5 | 395 / 128 |
| inv-006 | failing validation | webhook | needs_approval ✓ | total_mismatch | 10/10 | 11.4 | 3.8 | 502 / 344 |
| inv-005 again | re-delivery | webhook | no-op ✓ | – | – | 1.2 | – | 0 |
| inv-001 | scanned page | webhook | dead_letter ✓ | no text layer | – | 3.6 | – | 0 |

**Accuracy:**
- 6/6 routes and reason codes match the ground truth.
- All fields were correct on 6/6 invoices, including line items.
- No value was ungrounded.

**Time:**
- Per invoice, execution time was 9.9–15.3 s (median 12.6 s).
- The LLM call took 2.5–7.6 s of that (median about 3.4 s). Sheets calls took most of the
  rest, about 1–3 s each.

**Cost:**
- 6 LLM calls used 2,677 prompt and 1,503 completion tokens: **$0.0035** at list price
  (2026-11).
- The guard's own summary for the day went up by these 6 calls and tokens, no more.

**Results:**
- Three approval cards were sent (Telegram messages 7, 8 and 9) and later decided.
- The ledger got three `source=n8n` rows from the auto-approved invoices.

This run predates the claim steps and the commit-after-write poller. After those changes the
workflows were re-imported and checked live with one TEST delivery (inv-007): 202 after the
claim, auto-posted, the re-delivery a `duplicate` no-op, no token → 403; the TEST rows were
deleted afterwards. The webhook answered after 22 s, because it now waits for three more
Sheets calls.

## Demo

With `n8n-invoice.service` running, press **Approve** or **Reject** on an n8n card (titled
"Invoice n8n-… needs approval").
- **Within about 20 s:** the button shows a toast, and the card text gains the outcome and
  loses its buttons.
- **Approve:** the `ledger` tab gets a `posted` row with `decided_by=telegram:<user>` and
  `source=n8n`.
- **Reject:** the row is `rejected` instead.
- **Every decision:** `n8n_processed` records the decision.
- **A second press:** it is answered "Already decided".
- **A press from a user outside `APPROVER_USER_IDS`:** it is answered "Not an approver for this
  workflow.", and the card stays open.

Code-first cards ("Invoice #…") belong to the code-first build. Start `invoice-workflow serve`
(or `poll-approvals`) in the clone first, then press: a press made while no code-first poller
runs expires after about 150 s (per the Bot API server source, not measured).
