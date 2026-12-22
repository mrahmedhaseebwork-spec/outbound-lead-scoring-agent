"""Pydantic models shared across the pipeline."""

from __future__ import annotations

import hashlib
from datetime import date, datetime
from enum import StrEnum
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, field_validator


class Contact(BaseModel):
    """A person at a target company."""

    model_config = ConfigDict(frozen=True)

    name: str
    title: str
    email: str | None = None


class Company(BaseModel):
    """A target account. Identifiers for each data source are optional."""

    model_config = ConfigDict(frozen=True)

    id: str
    name: str
    domain: str
    industry: str
    employee_count: int = Field(ge=0)
    country: str = Field(description="ISO 3166-1 alpha-2 code, e.g. US, GB, DE")
    hubspot_id: str | None = None
    contacts: tuple[Contact, ...] = ()
    careers_board: str | None = Field(
        default=None, description="ATS board, e.g. 'greenhouse:acme' or 'lever:acme'"
    )
    meta_page_id: str | None = None
    crunchbase_permalink: str | None = None

    @field_validator("country")
    @classmethod
    def _upper_country(cls, value: str) -> str:
        return value.strip().upper()


class SignalName(StrEnum):
    ICP_FIT = "icp_fit"
    PAID_MEDIA = "paid_media"
    HIRING = "hiring"
    FUNDING = "funding"
    SENIORITY = "seniority"


SIGNAL_ORDER: tuple[SignalName, ...] = tuple(SignalName)


class SignalStatus(StrEnum):
    OK = "ok"
    UNAVAILABLE = "unavailable"  # the source failed after retries
    SKIPPED = "skipped"  # deliberately not checked (ICP gate or spend not approved)


class SignalResult(BaseModel):
    """Outcome of one signal check. ``detail`` feeds the reason string verbatim."""

    signal: SignalName
    status: SignalStatus = SignalStatus.OK
    strength: float = Field(default=0.0, ge=0.0, le=1.0)
    fired: bool = False
    detail: str = ""
    evidence: dict[str, Any] = Field(default_factory=dict)
    cost_usd: float = Field(default=0.0, ge=0.0)


class Tier(StrEnum):
    A = "A"
    B = "B"
    C = "C"


class Score(BaseModel):
    """Final scored output for one company."""

    company_id: str
    company_name: str
    domain: str
    hubspot_id: str | None
    score: int = Field(ge=0, le=100)
    tier: Tier
    reason: str
    signals: list[SignalResult]
    scored_at: datetime
    config_hash: str

    def fingerprint(self) -> str:
        """Stable hash of what gets written to the CRM, excluding the timestamp.

        Two runs that produce the same tier, score and reason have the same
        fingerprint, so the CRM write is skipped as a no-op.
        """
        raw = f"{self.tier}|{self.score}|{self.reason}"
        return hashlib.sha256(raw.encode()).hexdigest()[:16]

    def signal(self, name: SignalName) -> SignalResult | None:
        return next((s for s in self.signals if s.signal == name), None)


# ---- adapter payloads -----------------------------------------------------


class AdLibraryResult(BaseModel):
    source: str
    active_ads: int = Field(ge=0)
    ad_ids: list[str] = Field(default_factory=list)


class JobPosting(BaseModel):
    title: str
    url: str | None = None
    location: str | None = None


class FundingRound(BaseModel):
    round_type: str
    announced_on: date
    amount_usd: int | None = None
