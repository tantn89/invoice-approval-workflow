# Evaluation method

## Dataset

`invoice-eval generate` writes 40 PDF invoices and `ground-truth.json` from seed 20261123, as of
2026-11-23. The same seed gives byte-identical PDFs on Windows and Linux. The PDFs are
git-ignored; [`samples/`](../samples) keeps six of them. The ground truth used for the published
run is committed in [`results/20261123-gpt-4.1-mini/ground-truth.json`](../results/20261123-gpt-4.1-mini/ground-truth.json).

| Dimension | Values |
|---|---|
| Vendors | 8 known fictitious vendors (listed in `config/known-vendors.json`) and 2 unknown ones; all domains `.example` |
| Currencies | USD 17, GBP 10, EUR 9, VND 4 |
| Layouts | two-column 11, totals on top 8, table 7, letter 7, European labels 7 (German or French) |
| Number styles | `1,234.56`, `1.234,56`, VND `1.234.000` |
| Date styles | six; dd/mm/yyyy only when the day is above 12, so no date is ambiguous |
| Lines and tax | 1–12 lines; tax 0, 5, 7, 8, 8.25, 19, 20% |
| Expected routes | 24 auto-approve, 15 needs approval, 1 dead letter |

16 invoices are labelled traps (planted checks), each with the route and reason codes it must
produce: line sum ≠ subtotal (2), subtotal + tax ≠ total (2), due date before the invoice date
(2), duplicate of an earlier invoice (2: a different PDF in another layout and a new message,
with the same vendor, number and amounts, e.g. inv-031 for inv-002), unknown vendor (3), total
at or above the limit (4), image-only page (1). One more clean invoice is a "noisy copy" with a
rotated watermark, a printed-copy header and boilerplate with distractor amounts.

What the traps measure: most of them test the deterministic rules on top of a correct
extraction, not the model on a hard document; the model read 38 of 39 text PDFs fully right.
The grounding print formats were written for the same number and date formats the generator
prints, so grounding on other formats is not measured here.

A test checks the labels: a perfect extraction is fully grounded on every text PDF, and the
real validation and routing produce exactly the labelled reasons and route.

## Run

`invoice-eval run --passes 2` sends every PDF through the real pipeline: pypdf, the guard,
`gpt-4.1-mini`, grounding, validation, routing and the state machine. Each pass uses a fresh
throwaway database, the local SQLite ledger and the queue approver, so the live Sheet and
Telegram are untouched. The clock is pinned to the as-of date so date rules are stable. After
the invoices, one message is delivered again to check idempotency.

Each pass saves every invoice's outcome, extraction, reasons, LLM timing and tokens to
`pass-N.json`. `invoice-eval summarize <run_dir>` recomputes `summary.json` and `summary.md`
from those files alone, with no LLM call.

`invoice-eval regrade <run_dir>` re-grades a run after a rule change, also with no LLM call: it
replays each pass's stored model extractions through the current pipeline (PDF text,
grounding, validation, routing, state machine) on a fresh throwaway database, keeps the
measured LLM timings and tokens, and writes `<run_dir>-regraded/`.

## Metrics

- **Field accuracy:** exact match on the 39 text invoices: amounts as Decimals (`124.0` equals
  `124.00`), dates as ISO strings, text with whitespace collapsed and case ignored. Line items
  count as right only when the line count matches and every line's description, quantity,
  unit price and amount match; per-line accuracy is reported separately.
- **Document accuracy:** all ten fields right.
- **Grounding:** values not found in the PDF text, and whether those values were in fact wrong.
- **Routing:** positive = "routed to a human", and a dead letter counts as routed to a human
  (the scanned page). Precision and recall against the labelled route: recall is the share of
  invoices that needed a human and got one; precision is the share of invoices sent to a human
  that needed one.
- **Trap catch:** whether each trap's expected reason code is present.
- **Latency:** client wall time of the LLM call (includes the guard) and of the whole pipeline
  per invoice; p50, p95, max.
- **Cost:** token counts at `gpt-4.1-mini` list prices as of 2026-11 ($0.40 / $1.60 per
  million tokens).
- **Stability:** pass 1 against pass 2, by value (so `0.0` and `0` are the same), plus raw
  output identity reported separately.

## Published run (2026-11-23)

Summary: [`results/20261123-gpt-4.1-mini/summary.md`](../results/20261123-gpt-4.1-mini/summary.md).
Both passes: 97.4% documents fully right (38/39), 16/16 traps, routing precision 94.1% and
recall 100%, pipeline p50 4.12 s / 3.92 s and p95 6.72 s / 6.67 s, $0.00063 / $0.00064 per
invoice, identical values, routes and reasons. The guard's own log for the 78 calls gave the
same latency distribution (p50 3.9 s, p95 6.7 s, max 12.6 s). No call needed a retry.

The only wrong extraction, inv-036, is a VND invoice whose every amount was read 1000× too
small (`4.474.800` became `4474.8`): 5 unit prices, 5 line amounts, the subtotal and the total.
Grounding flagged all 12 values as ungrounded, so it went to a human (the one false positive).

**Re-graded on 2026-11-23** after the pre-release rule changes (known vendors bound to their tax
id, instruction-like text routed to a human, no grounding by the tail of a space-grouped
number): [`results/20261123-gpt-4.1-mini-regraded/summary.md`](../results/20261123-gpt-4.1-mini-regraded/summary.md).
No LLM call was made. Every status, route, reason code and ungrounded field is the same as in
the original run on all 40 invoices of both passes, so every published number stands.

## Live runs

The two live records come from the same seed and ground truth:
- [`results/n8n-live-20261123.json`](../results/n8n-live-20261123.json): six invoices through the
  n8n build (`invoice-n8n live-run`), with the same field comparison, plus a re-delivery and a
  scanned page.
- [`results/live-demo-20261123.json`](../results/live-demo-20261123.json): three invoices through
  the code-first build with the real Sheet and Telegram (`invoice-eval demo-live`). It records
  message ids only, never chat ids or tokens. It dates from the 15-column ledger (A..O), before
  the `source` column existed, so its Sheet row references are `A..O`.
- The n8n run's LLM call alone had a median of about 3.4 s (`llm_seconds`) against a 12.6 s
  median execution: the gap is Sheets I/O.

## Limits

The data is synthetic and was designed by the author around known failure modes. Rates on real
supplier invoices will differ. One model was measured. The live runs are small and show that
the plumbing works, not accuracy.
