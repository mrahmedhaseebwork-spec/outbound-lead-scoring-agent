"""Meta Ad Library: is the company running ads on Facebook / Instagram right now?"""

from __future__ import annotations

import json
import logging

import requests

from lead_scoring.adapters.base import AdLibrarySource, MockDataset
from lead_scoring.models import AdLibraryResult, Company
from lead_scoring.retry import PermanentSourceError, TransientSourceError, request_json

log = logging.getLogger(__name__)

# Graph API error codes that mean "slow down" rather than "you are wrong".
_THROTTLE_CODES = {4, 17, 32, 613, 80004}


class MockMetaAdsSource(AdLibrarySource):
    name = "meta_ads"

    def __init__(self, dataset: MockDataset) -> None:
        self.dataset = dataset

    def active_ads(self, company: Company) -> AdLibraryResult:
        value = self.dataset.get("meta_ads", company) or {}
        return AdLibraryResult(
            source=self.name,
            active_ads=int(value.get("active_ads", 0)),
            ad_ids=list(value.get("ad_ids", [])),
        )


class RealMetaAdsSource(AdLibrarySource):
    """Meta Ad Library API (``/ads_archive``).

    Needs an access token from an account that completed Meta's Ad Library API
    identity check. Searches by Facebook page id when known (precise), otherwise
    by company name (fuzzy).

    Known limitation: Meta only exposes non-political ads delivered in the EU/UK
    through this API (a Digital Services Act requirement), so set
    ``META_AD_COUNTRIES`` to EU/UK markets. For US-only advertisers the API
    returns nothing, which this adapter reports as zero ads.

    TODO(before production): confirm the Graph API version you are approved for
    and whether name search is accurate enough for your list; prefer page ids.
    """

    name = "meta_ads"
    BASE = "https://graph.facebook.com"

    def __init__(
        self,
        access_token: str,
        countries: list[str],
        api_version: str = "v21.0",
        session: requests.Session | None = None,
        page_cap: int = 3,
    ) -> None:
        self.token = access_token
        self.countries = countries
        self.api_version = api_version
        self.session = session or requests.Session()
        self.page_cap = page_cap

    def active_ads(self, company: Company) -> AdLibraryResult:
        params: dict[str, str | int] = {
            "access_token": self.token,
            "ad_reached_countries": json.dumps(self.countries),
            "ad_active_status": "ACTIVE",
            "fields": "id,page_name,ad_delivery_start_time",
            "limit": 100,
        }
        if company.meta_page_id:
            params["search_page_ids"] = json.dumps([company.meta_page_id])
        else:
            params["search_terms"] = company.name

        url: str | None = f"{self.BASE}/{self.api_version}/ads_archive"
        ad_ids: list[str] = []
        pages = 0
        while url and pages < self.page_cap:
            data = request_json(self.session, "GET", url, params=params if pages == 0 else None)
            self._raise_for_graph_error(data)
            ad_ids += [str(ad["id"]) for ad in data.get("data", []) if "id" in ad]
            url = data.get("paging", {}).get("next")
            pages += 1
        return AdLibraryResult(source=self.name, active_ads=len(ad_ids), ad_ids=ad_ids[:20])

    @staticmethod
    def _raise_for_graph_error(data: dict[str, object]) -> None:
        error = data.get("error")
        if not isinstance(error, dict):
            return
        code = error.get("code")
        message = str(error.get("message", "unknown Graph API error"))
        if code in _THROTTLE_CODES:
            raise TransientSourceError(f"Meta rate limit ({code}): {message}", retry_after=60)
        raise PermanentSourceError(f"Meta Graph API error ({code}): {message}")
