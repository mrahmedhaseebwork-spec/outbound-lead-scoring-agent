"""Retries with exponential backoff, a token-bucket rate limiter and an HTTP helper."""

from __future__ import annotations

import logging
import random
import threading
import time
from collections.abc import Callable
from typing import Any, TypeVar

import requests

log = logging.getLogger(__name__)
T = TypeVar("T")


class SourceError(Exception):
    """A data source call failed."""


class TransientSourceError(SourceError):
    """Worth retrying: timeouts, 429s, 5xx. ``retry_after`` is in seconds."""

    def __init__(self, message: str, retry_after: float | None = None) -> None:
        super().__init__(message)
        self.retry_after = retry_after


class PermanentSourceError(SourceError):
    """Not worth retrying: bad credentials, 4xx, malformed responses."""


def retry_call(
    fn: Callable[[], T],
    *,
    attempts: int = 4,
    base_delay: float = 0.5,
    max_delay: float = 30.0,
    label: str = "call",
    sleep: Callable[[float], None] | None = None,
) -> T:
    """Call ``fn``, retrying ``TransientSourceError`` with jittered exponential backoff.

    A ``retry_after`` hint from the server takes precedence over the computed delay.
    ``PermanentSourceError`` and any other exception propagate immediately.
    """
    for attempt in range(1, attempts + 1):
        try:
            return fn()
        except TransientSourceError as exc:
            if attempt == attempts:
                raise
            delay = exc.retry_after
            if delay is None:
                delay = min(max_delay, base_delay * 2 ** (attempt - 1))
                delay += random.uniform(0, delay * 0.25)
            delay = min(delay, max_delay)
            log.warning(
                "transient failure, retrying",
                extra={
                    "label": label,
                    "attempt": attempt,
                    "delay_s": round(delay, 2),
                    "error": str(exc),
                },
            )
            (sleep or time.sleep)(delay)
    raise AssertionError("unreachable")  # pragma: no cover


class RateLimiter:
    """Thread-safe token bucket: at most ``rate`` calls per second, bursts up to ``burst``."""

    def __init__(
        self,
        rate: float,
        burst: int | None = None,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self.rate = rate
        self.capacity = float(burst or max(1, int(rate)))
        self.tokens = self.capacity
        self.clock, self.sleep = clock, sleep
        self.updated = clock()
        self.lock = threading.Lock()

    def acquire(self) -> None:
        with self.lock:
            while True:
                now = self.clock()
                self.tokens = min(self.capacity, self.tokens + (now - self.updated) * self.rate)
                self.updated = now
                if self.tokens >= 1:
                    self.tokens -= 1
                    return
                self.sleep((1 - self.tokens) / self.rate)


def _retry_after(response: requests.Response) -> float | None:
    value = response.headers.get("Retry-After")
    if not value:
        return None
    try:
        return float(value)
    except ValueError:
        return None


def request_json(
    session: requests.Session,
    method: str,
    url: str,
    *,
    timeout: float = 20.0,
    **kwargs: Any,
) -> Any:
    """Make an HTTP request and return decoded JSON, mapping failures to source errors."""
    try:
        response = session.request(method, url, timeout=timeout, **kwargs)
    except (requests.Timeout, requests.ConnectionError) as exc:
        raise TransientSourceError(f"{method} {url}: {exc}") from exc
    except requests.RequestException as exc:
        raise PermanentSourceError(f"{method} {url}: {exc}") from exc

    if response.status_code == 429 or response.status_code >= 500:
        raise TransientSourceError(
            f"{method} {url}: HTTP {response.status_code}", _retry_after(response)
        )
    if response.status_code >= 400:
        raise PermanentSourceError(
            f"{method} {url}: HTTP {response.status_code} {response.text[:200]}"
        )
    if response.status_code == 204 or not response.content:
        return {}
    try:
        return response.json()
    except ValueError as exc:
        raise PermanentSourceError(f"{method} {url}: response was not JSON") from exc
