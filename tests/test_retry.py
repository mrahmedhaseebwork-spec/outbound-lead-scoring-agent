"""Retry/backoff, rate limiting and HTTP error mapping."""

from __future__ import annotations

import pytest
import requests

from fakes import FakeResponse, FakeSession
from lead_scoring.retry import (
    PermanentSourceError,
    RateLimiter,
    TransientSourceError,
    request_json,
    retry_call,
)


def flaky(failures: int, exc: Exception) -> tuple[list[int], object]:
    calls: list[int] = []

    def fn() -> str:
        calls.append(1)
        if len(calls) <= failures:
            raise exc
        return "ok"

    return calls, fn


def test_transient_errors_are_retried() -> None:
    sleeps: list[float] = []
    calls, fn = flaky(2, TransientSourceError("timeout"))
    assert retry_call(fn, attempts=4, base_delay=1, sleep=sleeps.append) == "ok"  # type: ignore[arg-type]
    assert len(calls) == 3 and len(sleeps) == 2 and sleeps[1] >= sleeps[0]


def test_retry_after_is_honoured() -> None:
    sleeps: list[float] = []
    _calls, fn = flaky(1, TransientSourceError("429", retry_after=7))
    retry_call(fn, sleep=sleeps.append)  # type: ignore[arg-type]
    assert sleeps == [7]


def test_permanent_errors_are_not_retried() -> None:
    calls, fn = flaky(5, PermanentSourceError("401"))
    with pytest.raises(PermanentSourceError):
        retry_call(fn, sleep=lambda _s: None)  # type: ignore[arg-type]
    assert len(calls) == 1


def test_gives_up_after_attempts() -> None:
    calls, fn = flaky(10, TransientSourceError("down"))
    with pytest.raises(TransientSourceError):
        retry_call(fn, attempts=3, sleep=lambda _s: None)  # type: ignore[arg-type]
    assert len(calls) == 3


@pytest.mark.parametrize(
    "response, error",
    [
        (FakeResponse(429, headers={"Retry-After": "3"}), TransientSourceError),
        (FakeResponse(503), TransientSourceError),
        (FakeResponse(401), PermanentSourceError),
        (FakeResponse(404), PermanentSourceError),
        (requests.Timeout("slow"), TransientSourceError),
        (requests.ConnectionError("dns"), TransientSourceError),
    ],
)
def test_http_error_mapping(response: object, error: type[Exception]) -> None:
    session = FakeSession(lambda m, u, kw: response)  # type: ignore[arg-type, return-value]
    with pytest.raises(error):
        request_json(session, "GET", "https://api.example/x")


def test_rate_limiter_spaces_calls() -> None:
    clock = {"t": 0.0}
    slept: list[float] = []

    def sleep(s: float) -> None:
        slept.append(s)
        clock["t"] += s

    limiter = RateLimiter(rate=2, burst=1, clock=lambda: clock["t"], sleep=sleep)
    for _ in range(3):
        limiter.acquire()
    assert sum(slept) == pytest.approx(1.0)
