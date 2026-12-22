"""Data source adapters and the factory that picks Mock or Real implementations."""

from __future__ import annotations

import logging
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from lead_scoring.adapters.base import (
    AdLibrarySource,
    FundingSource,
    HiringSource,
    MockDataset,
)
from lead_scoring.adapters.funding import MockFundingSource, RealFundingSource
from lead_scoring.adapters.google_ads import MockGoogleAdsSource, RealGoogleAdsSource
from lead_scoring.adapters.hiring import MockHiringSource, RealHiringSource
from lead_scoring.adapters.hubspot import CRMWriter, MockHubSpotWriter, RealHubSpotWriter
from lead_scoring.adapters.meta_ads import MockMetaAdsSource, RealMetaAdsSource
from lead_scoring.config import env_str
from lead_scoring.models import AdLibraryResult, Company, FundingRound
from lead_scoring.retry import PermanentSourceError

log = logging.getLogger(__name__)

Mode = Literal["mock", "real"]


@dataclass
class Sources:
    meta_ads: AdLibrarySource
    google_ads: AdLibrarySource
    hiring: HiringSource
    funding: FundingSource
    crm: CRMWriter


class _NotConfiguredAds(AdLibrarySource):
    def __init__(self, name: str, env_var: str) -> None:
        self._name, self.env_var = name, env_var

    def active_ads(self, company: Company) -> AdLibraryResult:
        raise PermanentSourceError(f"{self._name} not configured: set {self.env_var}")


class _NotConfiguredFunding(FundingSource):
    def latest_round(self, company: Company) -> FundingRound | None:
        raise PermanentSourceError("funding not configured: set CRUNCHBASE_API_KEY")


class _DryRunOnlyCRM(CRMWriter):
    """Used in real mode without a HubSpot token: reads nothing, refuses writes."""

    def read(self, ids: list[str]) -> dict[str, dict[str, object]]:
        return {}

    def batch_update(self, updates: list[dict[str, object]]) -> int:
        raise PermanentSourceError("HubSpot not configured: set HUBSPOT_PRIVATE_APP_TOKEN")


def build_sources(mode: Mode, *, mock_data: Path, state_dir: Path) -> Sources:
    """Build all sources. Real sources with missing credentials degrade, not crash."""
    if mode == "mock":
        dataset = MockDataset(mock_data)
        return Sources(
            meta_ads=MockMetaAdsSource(dataset),
            google_ads=MockGoogleAdsSource(dataset),
            hiring=MockHiringSource(dataset),
            funding=MockFundingSource(dataset),
            crm=MockHubSpotWriter(state_dir / "mock_hubspot.json"),
        )

    meta_token = env_str("META_ACCESS_TOKEN")
    countries = (env_str("META_AD_COUNTRIES") or "GB,DE,FR,NL,IE").split(",")
    serp_key = env_str("SERPAPI_API_KEY")
    cb_key = env_str("CRUNCHBASE_API_KEY")
    hs_token = env_str("HUBSPOT_PRIVATE_APP_TOKEN")

    for var, value in [
        ("META_ACCESS_TOKEN", meta_token),
        ("SERPAPI_API_KEY", serp_key),
        ("CRUNCHBASE_API_KEY", cb_key),
        ("HUBSPOT_PRIVATE_APP_TOKEN", hs_token),
    ]:
        if not value:
            log.warning(
                "credential missing; that source will report unavailable", extra={"env_var": var}
            )

    meta: AdLibrarySource = (
        RealMetaAdsSource(meta_token, [c.strip() for c in countries if c.strip()])
        if meta_token
        else _NotConfiguredAds("meta_ads", "META_ACCESS_TOKEN")
    )
    google: AdLibrarySource = (
        RealGoogleAdsSource(serp_key, rate_per_sec=float(env_str("SERPAPI_RATE_PER_SEC") or 1))
        if serp_key
        else _NotConfiguredAds("google_ads", "SERPAPI_API_KEY")
    )
    funding: FundingSource = (
        RealFundingSource(cb_key, rate_per_sec=float(env_str("FUNDING_RATE_PER_SEC") or 2))
        if cb_key
        else _NotConfiguredFunding()
    )
    crm: CRMWriter = (
        RealHubSpotWriter(hs_token, rate_per_sec=float(env_str("HUBSPOT_RATE_PER_SEC") or 8))
        if hs_token
        else _DryRunOnlyCRM()
    )
    return Sources(
        meta_ads=meta, google_ads=google, hiring=RealHiringSource(), funding=funding, crm=crm
    )
