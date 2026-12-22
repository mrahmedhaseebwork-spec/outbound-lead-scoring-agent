"""Signal evaluators: ICP, paid media, hiring, funding recency."""

from __future__ import annotations

from datetime import date

import pytest

from conftest import AS_OF, make_company
from lead_scoring.config import ScoringConfig
from lead_scoring.models import AdLibraryResult, FundingRound, JobPosting, SignalStatus
from lead_scoring.retry import PermanentSourceError
from lead_scoring.signals import (
    evaluate_funding,
    evaluate_hiring,
    evaluate_icp,
    evaluate_paid_media,
)


def test_full_icp(cfg: ScoringConfig) -> None:
    result = evaluate_icp(make_company(), cfg)
    assert result.strength == 1.0 and result.fired
    assert result.detail == "ICP fit (SaaS, 500 emp, US)"


@pytest.mark.parametrize("country", ["DE", "IE", "GB", "UK", "AU", "us"])
def test_country_groups_expand(cfg: ScoringConfig, country: str) -> None:
    assert evaluate_icp(make_company(country=country), cfg).evidence["checks"]["country"]


@pytest.mark.parametrize("employees, ok", [(99, False), (100, True), (2000, True), (2001, False)])
def test_employee_bounds_are_inclusive(cfg: ScoringConfig, employees: int, ok: bool) -> None:
    checks = evaluate_icp(make_company(employee_count=employees), cfg).evidence["checks"]
    assert checks["employees"] is ok


@pytest.mark.parametrize(
    "industry",
    ["ecommerce", "E-Commerce", "Lead Generation", "B2B SaaS", "Marketplace", "Mobile Apps"],
)
def test_industry_aliases(cfg: ScoringConfig, industry: str) -> None:
    assert evaluate_icp(make_company(industry=industry), cfg).evidence["checks"]["industry"]


def test_partial_icp_strength_and_detail(cfg: ScoringConfig) -> None:
    result = evaluate_icp(make_company(country="CA"), cfg)
    assert result.strength == pytest.approx(0.8)
    assert not result.fired
    assert result.detail == "outside ICP on CA"


def ads(n: int, source: str = "x") -> AdLibraryResult:
    return AdLibraryResult(source=source, active_ads=n)


def test_paid_media_both_one_none(cfg: ScoringConfig) -> None:
    assert evaluate_paid_media(ads(3), ads(1), cfg).strength == 1.0
    one = evaluate_paid_media(ads(0), ads(2), cfg)
    assert one.strength == 0.6 and one.detail == "Google ads live"
    assert evaluate_paid_media(ads(0), ads(0), cfg).strength == 0.0


def test_paid_media_partial_failure_is_noted(cfg: ScoringConfig) -> None:
    result = evaluate_paid_media(ads(4), PermanentSourceError("down"), cfg)
    assert result.status is SignalStatus.OK
    assert result.detail == "Meta ads live (Google check failed)"


def test_paid_media_unavailable_when_nothing_checked(cfg: ScoringConfig) -> None:
    result = evaluate_paid_media(PermanentSourceError("down"), None, cfg)
    assert result.status is SignalStatus.UNAVAILABLE


def test_hiring_filters_roles(cfg: ScoringConfig) -> None:
    jobs = [
        JobPosting(title=t)
        for t in [
            "Performance Marketing Manager",
            "Marketing Intern",
            "Sales Development Rep",
            "Backend Engineer",
            "Paid Social Lead",
            "Product Marketing Manager",
        ]
    ]
    result = evaluate_hiring(jobs, cfg)
    assert result.evidence["matched"] == ["Performance Marketing Manager", "Paid Social Lead"]
    assert result.strength == 1.0 and result.detail == "hiring 2 marketing roles"


def test_hiring_partial_credit(cfg: ScoringConfig) -> None:
    result = evaluate_hiring([JobPosting(title="Growth Marketing Manager")], cfg)
    assert result.strength == 0.5 and result.fired


def _round(months_ago_days: int, kind: str = "Series A") -> FundingRound:
    return FundingRound(
        round_type=kind, announced_on=date.fromordinal(AS_OF.toordinal() - months_ago_days)
    )


@pytest.mark.parametrize(
    "days, strength",
    [
        (30, 1.0),  # ~1 month
        (365, 1.0),  # 12 months: still full credit
        (457, 0.5),  # ~15 months: halfway through the decay
        (548, 0.0),  # 18 months: edge of the window
        (600, 0.0),  # outside the window
    ],
)
def test_funding_recency(cfg: ScoringConfig, days: int, strength: float) -> None:
    result = evaluate_funding(_round(days), AS_OF, cfg)
    assert result.strength == pytest.approx(strength, abs=0.02)


def test_funding_none_and_non_qualifying(cfg: ScoringConfig) -> None:
    assert evaluate_funding(None, AS_OF, cfg).strength == 0
    debt = evaluate_funding(_round(60, "Debt Financing"), AS_OF, cfg)
    assert debt.strength == 0 and "not a qualifying round" in debt.detail
