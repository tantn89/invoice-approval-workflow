"""Pure metric computation from ground truth and saved per-invoice outcomes (no I/O).

Comparison rules: text fields match after whitespace collapsing and case folding; dates as
ISO strings; amounts and quantities as Decimal values; `line_items` is correct only when the
count and every line (description, quantity, unit price, amount, in order) match.
"Routed to a human" means awaiting approval, dead-lettered or still failed.
"""

from __future__ import annotations

import json
import re
from collections import Counter
from decimal import Decimal, InvalidOperation
from typing import Any

FIELDS = ("vendor_name", "vendor_tax_id", "invoice_number", "invoice_date", "due_date",
          "currency", "subtotal", "tax", "total", "line_items")
TEXT_FIELDS = frozenset({"vendor_name", "vendor_tax_id", "invoice_number", "currency"})
MONEY_FIELDS = frozenset({"subtotal", "tax", "total"})
LINE_FIELDS = ("description", "quantity", "unit_price", "amount")
HUMAN_STATUSES = frozenset({"awaiting_approval", "dead_letter", "failed"})

# gpt-4.1-mini list prices, USD per 1M tokens (input, output), as published for the API.
PRICE_PER_MTOK = {"gpt-4.1-mini": (Decimal("0.40"), Decimal("1.60"))}


def _text(value: Any) -> str | None:
    return None if value is None else re.sub(r"\s+", " ", str(value)).strip().casefold()


def _dec(value: Any) -> Decimal | None:
    if value is None:
        return None
    try:
        return Decimal(str(value))
    except InvalidOperation:
        return None


def _line_ok(exp: dict[str, Any], act: dict[str, Any]) -> bool:
    return (_text(exp.get("description")) == _text(act.get("description"))
            and all(_dec(exp.get(k)) == _dec(act.get(k)) for k in LINE_FIELDS[1:]))


def field_correct(name: str, expected: dict[str, Any], actual: dict[str, Any]) -> bool:
    exp, act = expected.get(name), actual.get(name)
    if name in TEXT_FIELDS:
        return _text(exp) == _text(act)
    if name in MONEY_FIELDS:
        return _dec(exp) == _dec(act)
    if name == "line_items":
        exp_lines, act_lines = exp or [], act or []
        return len(exp_lines) == len(act_lines) and all(
            _line_ok(e, a) for e, a in zip(exp_lines, act_lines, strict=True))
    return exp == act  # dates: ISO strings or None


def compare_extraction(expected: dict[str, Any], actual: dict[str, Any] | None) -> dict[str, bool]:
    """Per-field correctness; a missing extraction makes every field wrong."""
    if actual is None:
        return dict.fromkeys(FIELDS, False)
    return {f: field_correct(f, expected, actual) for f in FIELDS}


def path_value_correct(path: str, expected: dict[str, Any], actual: dict[str, Any]) -> bool:
    """Correctness of one grounding path such as `total` or `line_items[2].amount`."""
    m = re.fullmatch(r"line_items\[(\d+)\]\.(\w+)", path)
    if m is None:
        return field_correct(path, expected, actual)
    i, attr = int(m.group(1)), m.group(2)
    exp_lines, act_lines = expected.get("line_items") or [], actual.get("line_items") or []
    if i >= len(exp_lines) or i >= len(act_lines):
        return False
    e, a = exp_lines[i], act_lines[i]
    if attr == "description":
        return _text(e.get(attr)) == _text(a.get(attr))
    return _dec(e.get(attr)) == _dec(a.get(attr))


def percentile(values: list[float], q: float) -> float | None:
    """Linear-interpolated percentile (q in 0..100), the numpy default; None when empty."""
    if not values:
        return None
    s = sorted(values)
    pos = (len(s) - 1) * q / 100
    lo = int(pos)
    hi = min(lo + 1, len(s) - 1)
    return s[lo] + (s[hi] - s[lo]) * (pos - lo)


def _latency(values: list[float]) -> dict[str, float | int | None]:
    def r(v: float | None) -> float | None:
        return None if v is None else round(v, 2)
    return {"n": len(values), "p50": r(percentile(values, 50)), "p95": r(percentile(values, 95)),
            "mean": r(sum(values) / len(values)) if values else None,
            "max": r(max(values)) if values else None}


def _ratio(num: int, den: int) -> float | None:
    return None if den == 0 else round(num / den, 4)


def _to_human(outcome: dict[str, Any]) -> bool:
    return outcome["status"] in HUMAN_STATUSES or outcome.get("route") == "needs_approval"


def _caught(code: str, outcome: dict[str, Any]) -> bool:
    if code == "no_text_layer":
        return outcome["status"] == "dead_letter" and "no text layer" in (
            outcome.get("dead_letter_reason") or "")
    return code in outcome.get("reason_codes", [])


def pass_metrics(truth: list[dict[str, Any]], outcomes: dict[str, dict[str, Any]],
                 model: str = "gpt-4.1-mini") -> dict[str, Any]:
    """Every metric for one pass. `truth` is the manifest's invoice list."""
    text_docs = [t for t in truth if t["variant"] != "scanned"]
    field_hits: Counter[str] = Counter()
    docs_all_ok = lines_ok = lines_total = 0
    wrong_fields = wrong_flagged = ungrounded_total = ungrounded_correct = 0
    docs_ungrounded = 0
    for t in text_docs:
        o = outcomes[t["doc_id"]]
        exp, act = t["extraction"], o.get("extraction")
        cmp = compare_extraction(exp, act)
        field_hits.update(f for f, ok in cmp.items() if ok)
        docs_all_ok += all(cmp.values())
        lines_total += len(exp["line_items"])
        if act is not None:
            lines_ok += sum(_line_ok(e, a) for e, a in zip(exp["line_items"],
                                                           act.get("line_items") or [],
                                                           strict=False))
        ungrounded = o.get("ungrounded_fields", [])
        docs_ungrounded += bool(ungrounded)
        ungrounded_total += len(ungrounded)
        if act is not None:
            ungrounded_correct += sum(path_value_correct(p, exp, act) for p in ungrounded)
            flagged_top = {p.split("[")[0].split(".")[0] for p in ungrounded}
            for f, ok in cmp.items():
                if not ok:
                    wrong_fields += 1
                    wrong_flagged += f in flagged_top
    n_text = len(text_docs)

    tp = fp = fn = tn = 0
    for t in truth:
        exp_h, got_h = t["expected"]["route"] != "auto_approve", _to_human(outcomes[t["doc_id"]])
        tp += exp_h and got_h
        fp += got_h and not exp_h
        fn += exp_h and not got_h
        tn += not exp_h and not got_h

    traps: dict[str, dict[str, Any]] = {}
    unexpected: Counter[str] = Counter()
    for t in truth:
        o = outcomes[t["doc_id"]]
        expected_codes = set(t["expected"]["reasons"])
        for code in t["expected"]["reasons"]:
            row = traps.setdefault(code, {"expected": 0, "caught": 0, "missed": []})
            row["expected"] += 1
            if _caught(code, o):
                row["caught"] += 1
            else:
                row["missed"].append(t["doc_id"])
        unexpected.update(c for c in o.get("reason_codes", []) if c not in expected_codes)

    statuses = Counter(outcomes[t["doc_id"]]["status"] for t in truth)
    llm_invoices = [outcomes[t["doc_id"]] for t in text_docs]
    calls = [c for o in llm_invoices for c in o.get("llm_calls", [])]
    prompt = sum(int(c.get("prompt_tokens") or 0) for c in calls)
    completion = sum(int(c.get("completion_tokens") or 0) for c in calls)
    price_in, price_out = PRICE_PER_MTOK.get(model, (Decimal(0), Decimal(0)))
    cost = (Decimal(prompt) * price_in + Decimal(completion) * price_out) / Decimal(1_000_000)
    dup_docs = [t for t in truth if "duplicate" in t["traps"]]
    return {
        "invoices": len(truth), "text_invoices": n_text,
        "field_accuracy": {f: _ratio(field_hits[f], n_text) for f in FIELDS},
        "line_item_accuracy": _ratio(lines_ok, lines_total),
        "document_all_fields_correct": _ratio(docs_all_ok, n_text),
        "documents_all_fields_correct_count": docs_all_ok,
        "grounding": {
            "invoices_with_ungrounded_values": docs_ungrounded,
            "ungrounded_values": ungrounded_total,
            "ungrounded_but_correct": ungrounded_correct,
            "wrong_fields": wrong_fields, "wrong_fields_flagged_by_grounding": wrong_flagged,
        },
        "routing": {
            "tp": tp, "fp": fp, "fn": fn, "tn": tn,
            "precision_needs_human": _ratio(tp, tp + fp), "recall_needs_human": _ratio(tp, tp + fn),
            "auto_approved_share": _ratio(statuses.get("posted", 0), len(truth)),
            "to_human_share": _ratio(tp + fp, len(truth)), "final_statuses": dict(statuses),
        },
        "traps": traps, "unexpected_reason_codes": dict(unexpected),
        "duplicates": {
            "duplicate_traps": len(dup_docs),
            "flagged": sum(_caught("possible_duplicate", outcomes[t["doc_id"]]) for t in dup_docs),
            "false_duplicate_flags": unexpected.get("possible_duplicate", 0),
        },
        "latency_seconds": {
            "llm_per_invoice": _latency([o["llm_seconds"] for o in llm_invoices]),
            "llm_per_call": _latency([c["seconds"] for c in calls]),
            "total_per_invoice": _latency([o["total_seconds"] for o in llm_invoices]),
        },
        "llm_calls": len(calls), "llm_failed_calls": sum(not c.get("ok") for c in calls),
        "tokens": {"prompt": prompt, "completion": completion,
                   "per_invoice_mean": _ratio(prompt + completion, len(llm_invoices))},
        "cost_usd": {"model": model, "total": float(round(cost, 6)),
                     "per_invoice": float(round(cost / max(len(llm_invoices), 1), 6)),
                     "prices_per_mtok": [str(price_in), str(price_out)]},
    }


def _canonical(value: Any) -> str:
    return json.dumps(value, sort_keys=True)


def stability(truth: list[dict[str, Any]], a: dict[str, dict[str, Any]],
              b: dict[str, dict[str, Any]]) -> dict[str, Any]:
    """How much two passes over the same PDFs differ (the LLM runs at temperature 0).

    `identical_extraction` compares values (0.0 equals 0); `identical_raw_output` compares
    the stored JSON exactly, so a pure formatting change shows up there only."""
    same_values = same_raw = same_route = same_reasons = 0
    field_diffs: Counter[str] = Counter()
    changed: list[str] = []
    raw_changed: list[str] = []
    for t in truth:
        oa, ob = a[t["doc_id"]], b[t["doc_id"]]
        ea, eb = oa.get("extraction"), ob.get("extraction")
        if _canonical(ea) == _canonical(eb):
            same_raw += 1
        else:
            raw_changed.append(t["doc_id"])
        if ea is None or eb is None:
            diffs = [] if ea is eb else list(FIELDS)
        else:
            diffs = [f for f in FIELDS if not field_correct(f, ea, eb)]
        if diffs:
            changed.append(t["doc_id"])
            field_diffs.update(diffs)
        else:
            same_values += 1
        same_route += _to_human(oa) == _to_human(ob)
        same_reasons += sorted(oa.get("reason_codes", [])) == sorted(ob.get("reason_codes", []))
    n = len(truth)
    return {"identical_extraction": _ratio(same_values, n),
            "identical_raw_output": _ratio(same_raw, n),
            "identical_routing": _ratio(same_route, n),
            "identical_reason_codes": _ratio(same_reasons, n),
            "fields_that_differed": dict(field_diffs), "changed_invoices": changed,
            "raw_output_changed_invoices": raw_changed}


def summarize(manifest: dict[str, Any], passes: list[dict[str, Any]]) -> dict[str, Any]:
    truth = manifest["invoices"]
    by_pass = [{o["doc_id"]: o for o in p["invoices"]} for p in passes]
    out: dict[str, Any] = {
        "seed": manifest["seed"], "as_of": manifest["as_of"],
        "thresholds": manifest["thresholds"],
        "passes": [{"pass": p["pass"], "model": p.get("model"), "started_at": p.get("started_at"),
                    "redelivery": p.get("redelivery"),
                    **pass_metrics(truth, outcomes, p.get("model") or "gpt-4.1-mini")}
                   for p, outcomes in zip(passes, by_pass, strict=True)],
    }
    if len(by_pass) >= 2:
        out["stability_pass1_vs_pass2"] = stability(truth, by_pass[0], by_pass[1])
    return out
