"""Funding: most recent funding round from a funding database."""

from __future__ import annotations

from datetime import date

import requests

from lead_scoring.adapters.base import FundingSource, MockDataset
from lead_scoring.models import Company, FundingRound
from lead_scoring.retry import PermanentSourceError, RateLimiter, request_json


class MockFundingSource(FundingSource):
    def __init__(self, dataset: MockDataset) -> None:
        self.dataset = dataset

    def latest_round(self, company: Company) -> FundingRound | None:
        value = self.dataset.get("funding", company)
        return FundingRound.model_validate(value) if value else None


class RealFundingSource(FundingSource):
    """Crunchbase API v4 organization lookup by permalink.

    Requires a Crunchbase API plan that includes the ``last_funding_at`` and
    ``last_funding_type`` fields. Paid per lookup, so it goes through the cost guard.

    TODO(before production): confirm your plan's field access and rate limit
    (set ``FUNDING_RATE_PER_SEC``), and map permalinks for your account list.
    """

    URL = "https://api.crunchbase.com/api/v4/entities/organizations/{permalink}"

    def __init__(
        self, api_key: str, rate_per_sec: float = 2.0, session: requests.Session | None = None
    ) -> None:
        self.api_key = api_key
        self.session = session or requests.Session()
        self.limiter = RateLimiter(rate_per_sec)

    def latest_round(self, company: Company) -> FundingRound | None:
        if not company.crunchbase_permalink:
            return None
        self.limiter.acquire()
        data = request_json(
            self.session,
            "GET",
            self.URL.format(permalink=company.crunchbase_permalink),
            params={"field_ids": "last_funding_at,last_funding_type,last_equity_funding_total"},
            headers={"X-cb-user-key": self.api_key},
        )
        props = data.get("properties") or {}
        when = props.get("last_funding_at")
        if not when:
            return None
        try:
            announced = date.fromisoformat(str(when)[:10])
        except ValueError as exc:
            raise PermanentSourceError(f"Crunchbase returned a bad date: {when!r}") from exc
        total = props.get("last_equity_funding_total") or {}
        amount = total.get("value_usd") if isinstance(total, dict) else None
        return FundingRound(
            round_type=str(props.get("last_funding_type", "unknown")).replace("_", " "),
            announced_on=announced,
            amount_usd=int(amount) if amount else None,
        )
