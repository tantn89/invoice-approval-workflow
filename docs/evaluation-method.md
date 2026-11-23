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

16 invoices are labelled traps, each with the route and reason codes it must produce: line sum
≠ subtotal (2), subtotal + tax ≠ total (2), due date before the invoice date (2), duplicate of
an earlier invoice in another layout and message (2), unknown vendor (3), total at or above the
limit (4), image-only page (1). One more clean invoice is a "noisy copy" with a rotated
watermark, a printed-copy header and boilerplate with distractor amounts.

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

## Metrics

- **Field accuracy:** exact match on the 39 text invoices: amounts as Decimals (`124.0` equals
  `124.00`), dates as ISO strings, text with whitespace collapsed and case ignored. Line items
  count as right only when the line count matches and every line's description, quantity,
  unit price and amount match; per-line accuracy is reported separately.
- **Document accuracy:** all ten fields right.
- **Grounding:** values not found in the PDF text, and whether those values were in fact wrong.
- **Routing:** positive = "sent to a human". Precision and recall against the labelled route.
  The dead-lettered scanned page counts as sent to a human.
- **Trap catch:** whether each trap's expected reason code is present.
- **Latency:** client wall time of the LLM call (includes the guard) and of the whole pipeline
  per invoice; p50, p95, max.
- **Cost:** token counts at `gpt-4.1-mini` list prices ($0.40 / $1.60 per million tokens).
- **Stability:** pass 1 against pass 2, by value (so `0.0` and `0` are the same), plus raw
  output identity reported separately.

## Published run (2026-11-23)

Summary: [`results/20261123-gpt-4.1-mini/summary.md`](../results/20261123-gpt-4.1-mini/summary.md).
Both passes: 97.4% documents fully right (38/39), 16/16 traps, routing precision 94.1% and
recall 100%, pipeline p50 4.12 s / 3.92 s and p95 6.72 s / 6.67 s, $0.00063 / $0.00064 per
invoice, identical values, routes and reasons. The guard's own log for the 78 calls gave the
same latency distribution (p50 3.9 s, p95 6.7 s, max 12.6 s). No call needed a retry.

The only wrong extraction, inv-036, is a VND invoice read as `4474.8` instead of `4.474.800`,
consistently on 5 lines, the subtotal and the total. Grounding flagged all 12 values, so it went
to a human (the one false positive).

## Live runs

The two live records come from the same seed and ground truth:
- [`results/n8n-live-20261123.json`](../results/n8n-live-20261123.json): six invoices through the
  n8n build (`invoice-n8n live-run`), with the same field comparison, plus a re-delivery and a
  scanned page.
- [`results/live-demo-20261123.json`](../results/live-demo-20261123.json): three invoices through
  the code-first build with the real Sheet and Telegram (`invoice-eval demo-live`). It records
  message ids only, never chat ids or tokens.

## Limits

The data is synthetic and was designed by the author around known failure modes. Rates on real
supplier invoices will differ. One model was measured. The live runs are small and show that
the plumbing works, not accuracy.
