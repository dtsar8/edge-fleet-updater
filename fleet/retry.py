"""Bounded retry policy for fleet campaigns (stage 2.8).

A retry never targets a device that is already Done. Only terminal failure
outcomes from RolloutOutcome are retryable; Done/Pending are not.
"""

from __future__ import annotations

from dataclasses import dataclass

# RolloutOutcome.value strings that are safe to retry.
RETRYABLE_OUTCOMES = {"failed", "rolled_back", "timeout"}


@dataclass
class RetryPolicy:
    """Bounded attempts with a fixed backoff between operator runs."""

    max_attempts: int = 2
    backoff_s: float = 1.0

    def __post_init__(self) -> None:
        if self.max_attempts < 1:
            raise ValueError("max_attempts must be >= 1")
        if self.backoff_s < 0:
            raise ValueError("backoff_s must be >= 0")


def is_retryable(outcome: str) -> bool:
    """Return True if *outcome* is a terminal failure worth retrying."""
    return outcome in RETRYABLE_OUTCOMES
