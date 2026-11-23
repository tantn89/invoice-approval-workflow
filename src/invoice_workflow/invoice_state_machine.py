"""Invoice statuses and the transitions the store will accept.

Happy path: received -> extracted -> validated -> (approved | awaiting_approval)
awaiting_approval -> approved | rejected; approved -> posted.
`failed` records the status to retry from (a run exhausted its in-call retries);
`dead_letter` is terminal and carries a reason. `rejected` is terminal and is never posted;
it still gets one ledger row with status "rejected" (ledger_ref records it) for the audit trail.
"""

from __future__ import annotations

from enum import StrEnum


class Status(StrEnum):
    RECEIVED = "received"
    EXTRACTED = "extracted"
    VALIDATED = "validated"
    AWAITING_APPROVAL = "awaiting_approval"
    APPROVED = "approved"
    REJECTED = "rejected"
    POSTED = "posted"
    FAILED = "failed"
    DEAD_LETTER = "dead_letter"


TERMINAL = frozenset({Status.POSTED, Status.REJECTED, Status.DEAD_LETTER})

# Statuses the pipeline advances on its own (awaiting_approval waits for a human).
RUNNABLE = frozenset({Status.RECEIVED, Status.EXTRACTED, Status.VALIDATED, Status.APPROVED})

_FAIL = {Status.FAILED, Status.DEAD_LETTER}

ALLOWED: dict[Status, frozenset[Status]] = {
    Status.RECEIVED: frozenset({Status.EXTRACTED, *_FAIL}),
    Status.EXTRACTED: frozenset({Status.VALIDATED, *_FAIL}),
    Status.VALIDATED: frozenset({Status.APPROVED, Status.AWAITING_APPROVAL, *_FAIL}),
    Status.AWAITING_APPROVAL: frozenset({Status.APPROVED, Status.REJECTED, Status.DEAD_LETTER}),
    Status.APPROVED: frozenset({Status.POSTED, *_FAIL}),
    Status.FAILED: frozenset(RUNNABLE | {Status.DEAD_LETTER}),
    Status.REJECTED: frozenset(),
    Status.POSTED: frozenset(),
    Status.DEAD_LETTER: frozenset(),
}


class InvalidTransition(RuntimeError):
    def __init__(self, current: Status, target: Status) -> None:
        super().__init__(f"transition {current} -> {target} is not allowed")
        self.current, self.target = current, target


def check_transition(current: Status, target: Status) -> None:
    if target not in ALLOWED[current]:
        raise InvalidTransition(current, target)
