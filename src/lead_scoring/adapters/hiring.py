"""Hiring: open marketing roles from the company's public job board.

Greenhouse, Lever and Ashby expose free, unauthenticated job-board APIs. Set a
company's ``careers_board`` to ``greenhouse:<token>``, ``lever:<company>`` or
``ashby:<org>``.
"""

from __future__ import annotations

from typing import Any

import requests

from lead_scoring.adapters.base import HiringSource, MockDataset
from lead_scoring.models import Company, JobPosting
from lead_scoring.retry import PermanentSourceError, request_json


class MockHiringSource(HiringSource):
    def __init__(self, dataset: MockDataset) -> None:
        self.dataset = dataset

    def open_roles(self, company: Company) -> list[JobPosting]:
        jobs = self.dataset.get("jobs", company) or []
        return [JobPosting.model_validate(j) for j in jobs]


class RealHiringSource(HiringSource):
    """Reads Greenhouse, Lever or Ashby public job boards."""

    def __init__(self, session: requests.Session | None = None) -> None:
        self.session = session or requests.Session()

    def open_roles(self, company: Company) -> list[JobPosting]:
        if not company.careers_board or ":" not in company.careers_board:
            # No known board: treat as "no evidence of hiring" rather than an error.
            return []
        provider, board = company.careers_board.split(":", 1)
        provider = provider.strip().lower()
        if provider == "greenhouse":
            return self._greenhouse(board)
        if provider == "lever":
            return self._lever(board)
        if provider == "ashby":
            return self._ashby(board)
        raise PermanentSourceError(f"unsupported careers board provider: {provider}")

    def _greenhouse(self, board: str) -> list[JobPosting]:
        data = request_json(
            self.session, "GET", f"https://boards-api.greenhouse.io/v1/boards/{board}/jobs"
        )
        return [
            JobPosting(
                title=j.get("title", ""),
                url=j.get("absolute_url"),
                location=(j.get("location") or {}).get("name"),
            )
            for j in data.get("jobs", [])
        ]

    def _lever(self, board: str) -> list[JobPosting]:
        data: list[dict[str, Any]] = request_json(
            self.session,
            "GET",
            f"https://api.lever.co/v0/postings/{board}",
            params={"mode": "json"},
        )
        return [
            JobPosting(
                title=j.get("text", ""),
                url=j.get("hostedUrl"),
                location=(j.get("categories") or {}).get("location"),
            )
            for j in data
        ]

    def _ashby(self, board: str) -> list[JobPosting]:
        data = request_json(
            self.session, "GET", f"https://api.ashbyhq.com/posting-api/job-board/{board}"
        )
        return [
            JobPosting(title=j.get("title", ""), url=j.get("jobUrl"), location=j.get("location"))
            for j in data.get("jobs", [])
        ]
