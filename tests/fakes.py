"""Fake HTTP session for offline tests of the real adapters."""

from __future__ import annotations

import json
from collections.abc import Callable
from typing import Any

import requests


class FakeResponse:
    def __init__(
        self, status: int = 200, body: Any = None, headers: dict[str, str] | None = None
    ) -> None:
        self.status_code = status
        self.headers = headers or {}
        self._body = body if body is not None else {}
        self.text = json.dumps(self._body)
        self.content = self.text.encode()

    def json(self) -> Any:
        return self._body


Handler = Callable[[str, str, dict[str, Any]], FakeResponse | Exception]


class FakeSession(requests.Session):
    """Routes requests to ``handler(method, url, kwargs)`` and records every call."""

    def __init__(self, handler: Handler) -> None:
        super().__init__()
        self.handler = handler
        self.calls: list[tuple[str, str, dict[str, Any]]] = []

    def request(self, method: str, url: str, *args: Any, **kwargs: Any) -> Any:  # type: ignore[override]
        self.calls.append((method, url, kwargs))
        result = self.handler(method, url, kwargs)
        if isinstance(result, Exception):
            raise result
        return result
