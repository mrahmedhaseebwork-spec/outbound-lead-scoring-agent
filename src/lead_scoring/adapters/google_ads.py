"""Google Ads Transparency Center: is the company running Google ads right now?

Google publishes no official API for the Transparency Center. The real adapter
uses a SERP API provider (SerpApi's ``google_ads_transparency_center`` engine)
that queries it on your behalf. This is a paid, per-search source, so it goes
through the cost guard.
"""

from __future__ import annotations

import requests

from lead_scoring.adapters.base import AdLibrarySource, MockDataset
from lead_scoring.models import AdLibraryResult, Company
from lead_scoring.retry import PermanentSourceError, RateLimiter, request_json


class MockGoogleAdsSource(AdLibrarySource):
    name = "google_ads"

    def __init__(self, dataset: MockDataset) -> None:
        self.dataset = dataset

    def active_ads(self, company: Company) -> AdLibraryResult:
        value = self.dataset.get("google_ads", company) or {}
        return AdLibraryResult(
            source=self.name,
            active_ads=int(value.get("active_ads", 0)),
            ad_ids=list(value.get("ad_ids", [])),
        )


class RealGoogleAdsSource(AdLibrarySource):
    """Ads Transparency Center lookup by advertiser domain, via SerpApi.

    TODO(before production): check the response field names against the
    provider's current docs (this adapter reads ``ad_creatives``) and set
    ``SERPAPI_RATE_PER_SEC`` to your plan's throughput.
    """

    name = "google_ads"
    URL = "https://serpapi.com/search.json"

    def __init__(
        self,
        api_key: str,
        region: str | None = None,
        rate_per_sec: float = 1.0,
        session: requests.Session | None = None,
    ) -> None:
        self.api_key = api_key
        self.region = region
        self.session = session or requests.Session()
        self.limiter = RateLimiter(rate_per_sec)

    def active_ads(self, company: Company) -> AdLibraryResult:
        params = {
            "engine": "google_ads_transparency_center",
            "text": company.domain,
            "api_key": self.api_key,
        }
        if self.region:
            params["region"] = self.region
        self.limiter.acquire()
        data = request_json(self.session, "GET", self.URL, params=params)
        if "error" in data:
            message = str(data["error"])
            if "hasn't returned any results" in message.lower():
                return AdLibraryResult(source=self.name, active_ads=0)
            raise PermanentSourceError(f"SerpApi: {message}")
        creatives = data.get("ad_creatives") or []
        ids = [str(c.get("id") or c.get("target_domain") or i) for i, c in enumerate(creatives)]
        return AdLibraryResult(source=self.name, active_ads=len(creatives), ad_ids=ids[:20])
