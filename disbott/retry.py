"""Retry, exponential backoff, jitter, and rate-limit wait policy."""

from __future__ import annotations

from dataclasses import dataclass
import logging
import random
import threading
import time
from typing import Callable, TypeVar

from .exceptions import DisbottError, DiscordRateLimitError, raise_if_cancelled

T = TypeVar("T")
_LOG = logging.getLogger("disbott.retry")


@dataclass(frozen=True)
class RetryPolicy:
    """Configuration controlling retry behavior for transient failures."""

    max_attempts: int = 5
    base_delay: float = 2.0
    max_delay: float = 120.0
    backoff_factor: float = 2.0
    jitter: float = 0.25

    def compute_delay(self, attempt: int, exc: Exception | None = None) -> float:
        """Compute wait duration before next retry, honoring Discord Retry-After."""
        if isinstance(exc, DiscordRateLimitError) and exc.retry_after is not None:
            return max(0.5, float(exc.retry_after) + 1.0)
        exp = self.base_delay * (self.backoff_factor ** max(0, attempt - 1))
        capped = min(self.max_delay, exp)
        spread = capped * self.jitter
        return max(0.1, capped + random.uniform(-spread, spread))


def cancellable_sleep(delay: float, cancel_event: threading.Event | None, what: str = "Operation") -> None:
    """Backoff sleep for execute_with_retry that wakes and raises OperationCancelledError on cancel."""
    if cancel_event is None:
        time.sleep(delay)
        return
    cancel_event.wait(delay)
    raise_if_cancelled(cancel_event, what)


def is_retryable_exception(exc: Exception) -> bool:
    """Default predicate distinguishing transient errors from fatal ones."""
    if isinstance(exc, DisbottError):
        return exc.retryable
    return isinstance(exc, (TimeoutError, ConnectionError, OSError))


def execute_with_retry(
    operation: Callable[[], T],
    *,
    policy: RetryPolicy | None = None,
    operation_name: str = "operation",
    should_retry: Callable[[Exception], bool] = is_retryable_exception,
    on_retry: Callable[[int, int, float, Exception], None] | None = None,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> T:
    """Execute a callable with bounded exponential backoff retries."""
    active_policy = policy or RetryPolicy()
    last_exc: Exception | None = None

    for attempt in range(1, active_policy.max_attempts + 1):
        try:
            return operation()
        except Exception as exc:
            last_exc = exc
            if attempt >= active_policy.max_attempts or not should_retry(exc):
                raise
            delay = active_policy.compute_delay(attempt, exc)
            _LOG.warning(
                "%s failed (attempt %d/%d): %s — retrying in %.1fs",
                operation_name,
                attempt,
                active_policy.max_attempts,
                exc,
                delay,
            )
            if on_retry is not None:
                on_retry(attempt, active_policy.max_attempts, delay, exc)
            sleep_fn(delay)

    assert last_exc is not None
    raise last_exc
