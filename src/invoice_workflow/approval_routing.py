"""Decide whether an invoice is auto-approved or needs a human."""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Literal

from .validation_rules import Issue

Route = Literal["auto_approve", "needs_approval"]


@dataclass(frozen=True)
class RoutingDecision:
    route: Route
    reasons: list[str] = field(default_factory=list)

    def to_json(self) -> str:
        return json.dumps({"route": self.route, "reasons": self.reasons})


def route_invoice(issues: list[Issue], total: Decimal, threshold: Decimal) -> RoutingDecision:
    """Auto-approve only a clean invoice strictly below the threshold; otherwise list why."""
    reasons = [f"{i.code}: {i.message}" for i in issues]
    if total >= threshold:
        reasons.append(f"amount_over_threshold: total {total} >= auto-approve limit {threshold}")
    if reasons:
        return RoutingDecision("needs_approval", reasons)
    return RoutingDecision("auto_approve")
