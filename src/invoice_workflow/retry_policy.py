"""Error classes shared by the adapters and exponential-backoff retries for external calls."""

from __future__ import annotations

import random
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import TypeVar

T = TypeVar("T")


class TransientError(RuntimeError):
    """Worth retrying: timeouts, connection resets, HTTP 429/5xx, malformed LLM output."""


class PermanentError(RuntimeError):
    """Retrying cannot help: bad input, HTTP 4xx (auth, guard block), unreadable PDF."""


@dataclass
class RetryPolicy:
    attempts: int = 3
    base_seconds: float = 1.0
    max_seconds: float = 30.0
    sleep: Callable[[float], None] = field(default=time.sleep)
    jitter: Callable[[], float] = field(default=random.random)  # jitter only, not security

    def delay(self, attempt: int) -> float:
        """Delay after failed attempt `attempt` (1-based): base * 2^(n-1), capped, +-25%."""
        raw = min(self.max_seconds, self.base_seconds * float(2 ** (attempt - 1)))
        return raw * (0.75 + 0.5 * self.jitter())

    def call(self, fn: Callable[[], T],
             on_retry: Callable[[int, TransientError, float], None] | None = None) -> T:
        """Run `fn`, retrying TransientError up to `attempts` times. PermanentError and any
        other exception propagate immediately; the last TransientError is re-raised."""
        for attempt in range(1, self.attempts + 1):
            try:
                return fn()
            except TransientError as exc:
                if attempt == self.attempts:
                    raise
                wait = self.delay(attempt)
                if on_retry is not None:
                    on_retry(attempt, exc, wait)
                self.sleep(wait)
        raise AssertionError("unreachable")  # pragma: no cover


def next_run_delay(failed_runs: int, base_seconds: float, cap_seconds: float = 3600) -> float:
    """Backoff between whole pipeline runs of a `failed` invoice (1-based failed_runs)."""
    return float(min(cap_seconds, base_seconds * 60 * 2 ** (failed_runs - 1)))
