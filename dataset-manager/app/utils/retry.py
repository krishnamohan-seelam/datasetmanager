"""
Shared retry/backoff helper for connecting to external services.
"""

import logging
import random
import time
from typing import Callable, Tuple, Type, TypeVar

logger = logging.getLogger(__name__)

T = TypeVar("T")


def with_retry(
    fn: Callable[[], T],
    attempts: int = 10,
    backoff: float = 1.0,
    *,
    max_backoff: float = 8.0,
    max_total_wait: float = 30.0,
    retry_on: Tuple[Type[BaseException], ...] = (Exception,),
    description: str = "operation",
) -> T:
    """Call `fn` until it succeeds, with jittered exponential backoff.

    Gives up, re-raising the last error, after `attempts` calls or when the
    next sleep would end more than `max_total_wait` seconds after the first
    call started. A call already in progress is not interrupted, so `fn` needs
    its own timeout.

    Args:
        fn: Zero-argument callable to run.
        attempts: Maximum number of calls.
        backoff: Base delay in seconds, doubled after each failure.
        max_backoff: Upper limit for a single delay.
        max_total_wait: Time budget in seconds across all attempts.
        retry_on: Exception types worth retrying; others propagate at once.
        description: Used in log messages.
    """
    if attempts < 1:
        raise ValueError("attempts must be at least 1")

    deadline = time.monotonic() + max_total_wait

    for attempt in range(1, attempts + 1):
        try:
            return fn()
        except retry_on as exc:
            # Jitter keeps several processes from reconnecting in lockstep.
            delay = min(backoff * 2 ** (attempt - 1), max_backoff)
            delay *= random.uniform(0.5, 1.0)

            if attempt == attempts or time.monotonic() + delay > deadline:
                raise

            logger.warning(
                f"{description} failed (attempt {attempt}/{attempts}): {exc}. "
                f"Retrying in {delay:.1f}s"
            )
            time.sleep(delay)
