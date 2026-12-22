"""Source interfaces. Every data source has a Mock and a Real implementation."""

from __future__ import annotations

import json
import threading
from abc import ABC, abstractmethod
from pathlib import Path
from typing import Any, ClassVar

from lead_scoring.models import AdLibraryResult, Company, FundingRound, JobPosting
from lead_scoring.retry import PermanentSourceError, TransientSourceError


class Source(ABC):
    """Base for signal data sources. ``name`` keys the cost table in scoring.yaml."""

    name: ClassVar[str]


class AdLibrarySource(Source):
    @abstractmethod
    def active_ads(self, company: Company) -> AdLibraryResult:
        """Count ads currently running for ``company``."""


class HiringSource(Source):
    name = "hiring"

    @abstractmethod
    def open_roles(self, company: Company) -> list[JobPosting]:
        """All currently open job postings for ``company``."""


class FundingSource(Source):
    name = "funding"

    @abstractmethod
    def latest_round(self, company: Company) -> FundingRound | None:
        """Most recent funding round, or ``None`` if none is known."""


class MockDataset:
    """Fixture data for mock adapters, keyed by company domain.

    Supports failure injection per source, so retries and degraded runs can be
    seen without real outages:

    * ``{"error": "transient", "fail_times": 2}`` fails twice, then succeeds.
    * ``{"error": "permanent"}`` always fails.
    """

    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)
        self.data: dict[str, dict[str, Any]] = json.loads(self.path.read_text(encoding="utf-8"))
        self._attempts: dict[tuple[str, str], int] = {}
        self._lock = threading.Lock()

    def get(self, source: str, company: Company) -> Any:
        entry = self.data.get(company.domain, {}).get(source)
        if isinstance(entry, dict) and "error" in entry:
            key = (source, company.domain)
            with self._lock:
                self._attempts[key] = self._attempts.get(key, 0) + 1
                attempt = self._attempts[key]
            if entry["error"] == "permanent":
                raise PermanentSourceError(
                    f"mock {source}: source unavailable for {company.domain}"
                )
            if attempt <= int(entry.get("fail_times", 1)):
                raise TransientSourceError(
                    f"mock {source}: simulated timeout (attempt {attempt})", retry_after=0.01
                )
            return entry.get("value")
        return entry
