"""Signal checks: turn raw source data into ``SignalResult`` objects.

The ``evaluate_*`` functions are pure and deterministic. ``SignalRunner`` wraps
them with data fetching, retries, cost tracking and the paid-source gate. The
agent's tools call ``SignalRunner``.
"""

from __future__ import annotations

import logging
import threading
from collections.abc import Callable
from datetime import date
from typing import TypeVar

from lead_scoring.adapters import Sources
from lead_scoring.config import IcpConfig, ScoringConfig
from lead_scoring.models import (
    AdLibraryResult,
    Company,
    FundingRound,
    JobPosting,
    SignalName,
    SignalResult,
    SignalStatus,
)
from lead_scoring.retry import SourceError, retry_call
from lead_scoring.titles import best_decision_maker

log = logging.getLogger(__name__)
T = TypeVar("T")

PAID_SOURCES = ("google_ads", "funding")


def _fired(strength: float, cfg: ScoringConfig) -> bool:
    return strength >= cfg.fire_threshold


# ---- pure evaluators ------------------------------------------------------


def canonical_industry(industry: str, icp: IcpConfig) -> str:
    key = " ".join(industry.lower().replace("-", " ").split())
    aliases = {
        " ".join(k.lower().replace("-", " ").split()): v.lower()
        for k, v in icp.industry_aliases.items()
    }
    if key in aliases:
        return aliases[key]
    for target in icp.industries:
        if key == " ".join(target.lower().replace("-", " ").split()):
            return target.lower()
    return industry.lower()


def allowed_countries(icp: IcpConfig) -> set[str]:
    codes: set[str] = set()
    for entry in icp.countries:
        codes.update(c.upper() for c in icp.country_groups.get(entry, [entry]))
    return codes


def evaluate_icp(company: Company, cfg: ScoringConfig) -> SignalResult:
    icp = cfg.icp
    industry = canonical_industry(company.industry, icp)
    checks = {
        "employees": icp.employees.min <= company.employee_count <= icp.employees.max,
        "industry": industry in {i.lower() for i in icp.industries},
        "country": company.country in allowed_countries(icp),
    }
    weights = icp.sub_weights.model_dump()
    total = sum(weights.values()) or 1.0
    strength = round(sum(weights[k] for k, ok in checks.items() if ok) / total, 4)

    label = {"saas": "SaaS", "e-commerce": "e-commerce"}.get(industry, industry)
    if all(checks.values()):
        detail = f"ICP fit ({label}, {company.employee_count} emp, {company.country})"
    else:
        misses = []
        if not checks["employees"]:
            misses.append(f"{company.employee_count} emp")
        if not checks["industry"]:
            misses.append(f"{company.industry}")
        if not checks["country"]:
            misses.append(f"{company.country}")
        detail = f"outside ICP on {', '.join(misses)}"
    return SignalResult(
        signal=SignalName.ICP_FIT,
        strength=strength,
        fired=all(checks.values()),
        detail=detail,
        evidence={"checks": checks, "industry": industry},
    )


def evaluate_paid_media(
    meta: AdLibraryResult | SourceError,
    google: AdLibraryResult | SourceError | None,
    cfg: ScoringConfig,
) -> SignalResult:
    """``google`` is ``None`` when the paid lookup was not authorised."""
    pm = cfg.paid_media
    live: list[str] = []
    failed: list[str] = []
    evidence: dict[str, object] = {}
    for label, result in (("Meta", meta), ("Google", google)):
        if result is None:
            evidence[label.lower()] = "not checked"
        elif isinstance(result, SourceError):
            failed.append(label)
            evidence[label.lower()] = f"error: {result}"
        else:
            evidence[label.lower()] = result.active_ads
            if result.active_ads >= pm.min_active_ads:
                live.append(label)

    google_missing = google is None or isinstance(google, SourceError)
    if isinstance(meta, SourceError) and google_missing:
        return SignalResult(
            signal=SignalName.PAID_MEDIA,
            status=SignalStatus.UNAVAILABLE,
            detail="ad libraries unavailable",
            evidence=evidence,
        )

    strength = pm.strength_both if len(live) == 2 else pm.strength_one if live else 0.0
    detail = f"{' + '.join(live)} ads live" if live else "no live ads found"
    notes = [f"{f} check failed" for f in failed]
    if google is None:
        notes.append("Google not checked")
    if notes:
        detail += f" ({', '.join(notes)})"
    return SignalResult(
        signal=SignalName.PAID_MEDIA,
        strength=strength,
        fired=_fired(strength, cfg),
        detail=detail,
        evidence=evidence,
    )


def marketing_roles(jobs: list[JobPosting], cfg: ScoringConfig) -> list[str]:
    hits = []
    for job in jobs:
        title = job.title.lower()
        if any(x.lower() in title for x in cfg.hiring.exclude_keywords):
            continue
        if any(k.lower() in title for k in cfg.hiring.role_keywords):
            hits.append(job.title)
    return hits


def evaluate_hiring(jobs: list[JobPosting], cfg: ScoringConfig) -> SignalResult:
    roles = marketing_roles(jobs, cfg)
    strength = round(min(1.0, len(roles) / cfg.hiring.full_credit_roles), 4)
    if roles:
        noun = "role" if len(roles) == 1 else "roles"
        detail = f"hiring {len(roles)} marketing {noun}"
    else:
        detail = "no marketing roles open"
    return SignalResult(
        signal=SignalName.HIRING,
        strength=strength,
        fired=_fired(strength, cfg),
        detail=detail,
        evidence={"matched": roles, "open_roles_total": len(jobs)},
    )


def months_between(earlier: date, later: date) -> float:
    return round((later - earlier).days / 30.4375, 2)


def evaluate_funding(round_: FundingRound | None, as_of: date, cfg: ScoringConfig) -> SignalResult:
    fc = cfg.funding
    if round_ is None:
        return SignalResult(signal=SignalName.FUNDING, detail="no funding on record")
    age = months_between(round_.announced_on, as_of)
    qualifying = round_.round_type.lower() in {r.lower() for r in fc.qualifying_rounds}
    evidence = {
        "round_type": round_.round_type,
        "announced_on": round_.announced_on.isoformat(),
        "months_ago": age,
        "amount_usd": round_.amount_usd,
    }
    if not qualifying:
        return SignalResult(
            signal=SignalName.FUNDING,
            evidence=evidence,
            detail=f"{round_.round_type} not a qualifying round",
        )
    if age < 0 or age > fc.window_months:
        return SignalResult(
            signal=SignalName.FUNDING,
            evidence=evidence,
            detail=f"last raise {int(age)}mo ago (outside {int(fc.window_months)}mo)",
        )
    if age <= fc.full_credit_months:
        strength = 1.0
    else:
        span = fc.window_months - fc.full_credit_months
        strength = round(max(0.0, (fc.window_months - age) / span), 4)
    return SignalResult(
        signal=SignalName.FUNDING,
        strength=strength,
        fired=_fired(strength, cfg),
        detail=f"{round_.round_type.title()} {int(age)}mo ago",
        evidence=evidence,
    )


def evaluate_seniority(company: Company, cfg: ScoringConfig) -> SignalResult:
    match = best_decision_maker(company.contacts, cfg.seniority)
    if match is None:
        return SignalResult(
            signal=SignalName.SENIORITY,
            detail="no decision maker on file",
            evidence={"contacts_checked": len(company.contacts)},
        )
    return SignalResult(
        signal=SignalName.SENIORITY,
        strength=match.strength,
        fired=_fired(match.strength, cfg),
        detail=f"{match.contact.title} on file",
        evidence={
            "contact": match.contact.name,
            "title": match.contact.title,
            "level": match.level,
        },
    )


def skipped(signal: SignalName, why: str) -> SignalResult:
    return SignalResult(signal=signal, status=SignalStatus.SKIPPED, detail=why)


# ---- runner ---------------------------------------------------------------


class SignalRunner:
    """Fetches data for each signal with retries, tracks paid spend, applies the gates.

    ``allow_paid`` is set by the cost guard before any company is scored. When it
    is ``False``, paid sources are never called.
    """

    def __init__(
        self,
        sources: Sources,
        cfg: ScoringConfig,
        as_of: date,
        *,
        retry_attempts: int = 4,
        retry_base_delay: float = 0.5,
        on_spend: Callable[[str, float], None] | None = None,
    ) -> None:
        self.sources = sources
        self.cfg = cfg
        self.as_of = as_of
        self.allow_paid = False
        self.retry_attempts = retry_attempts
        self.retry_base_delay = retry_base_delay
        self.on_spend = on_spend
        self.spent_usd = 0.0
        self._lock = threading.Lock()

    def cost(self, source: str) -> float:
        return float(self.cfg.costs.per_lookup_usd.get(source, 0.0))

    def paid_allowed_for(self, icp: SignalResult) -> bool:
        return icp.strength >= self.cfg.icp.min_strength_for_paid_checks

    def _fetch(self, source: str, company: Company, fn: Callable[[], T]) -> T:
        try:
            return retry_call(
                fn,
                attempts=self.retry_attempts,
                base_delay=self.retry_base_delay,
                label=f"{source}:{company.domain}",
            )
        finally:
            price = self.cost(source)
            if price:
                with self._lock:
                    self.spent_usd += price
                if self.on_spend:
                    self.on_spend(source, price)

    def check_icp(self, company: Company) -> SignalResult:
        return evaluate_icp(company, self.cfg)

    def check_paid_media(self, company: Company, icp: SignalResult) -> SignalResult:
        meta: AdLibraryResult | SourceError
        try:
            meta = self._fetch(
                "meta_ads", company, lambda: self.sources.meta_ads.active_ads(company)
            )
        except SourceError as exc:
            log.warning("meta ads unavailable", extra={"company": company.id, "error": str(exc)})
            meta = exc

        google: AdLibraryResult | SourceError | None = None
        if self.allow_paid and self.paid_allowed_for(icp):
            try:
                google = self._fetch(
                    "google_ads", company, lambda: self.sources.google_ads.active_ads(company)
                )
            except SourceError as exc:
                log.warning(
                    "google ads unavailable", extra={"company": company.id, "error": str(exc)}
                )
                google = exc
        result = evaluate_paid_media(meta, google, self.cfg)
        cost = self.cost("google_ads") if google is not None else 0.0
        return result.model_copy(update={"cost_usd": cost})

    def check_hiring(self, company: Company) -> SignalResult:
        try:
            jobs = self._fetch("hiring", company, lambda: self.sources.hiring.open_roles(company))
        except SourceError as exc:
            log.warning(
                "hiring source unavailable", extra={"company": company.id, "error": str(exc)}
            )
            return SignalResult(
                signal=SignalName.HIRING,
                status=SignalStatus.UNAVAILABLE,
                detail="careers source unavailable",
                evidence={"error": str(exc)},
            )
        return evaluate_hiring(jobs, self.cfg)

    def check_funding(self, company: Company, icp: SignalResult) -> SignalResult:
        if not self.paid_allowed_for(icp):
            return skipped(SignalName.FUNDING, "funding not checked (below ICP gate)")
        if not self.allow_paid:
            return skipped(SignalName.FUNDING, "funding not checked (spend not approved)")
        try:
            round_ = self._fetch(
                "funding", company, lambda: self.sources.funding.latest_round(company)
            )
        except SourceError as exc:
            log.warning(
                "funding source unavailable", extra={"company": company.id, "error": str(exc)}
            )
            return SignalResult(
                signal=SignalName.FUNDING,
                status=SignalStatus.UNAVAILABLE,
                detail="funding source unavailable",
                evidence={"error": str(exc)},
                cost_usd=self.cost("funding"),
            )
        result = evaluate_funding(round_, self.as_of, self.cfg)
        return result.model_copy(update={"cost_usd": self.cost("funding")})

    def check_seniority(self, company: Company) -> SignalResult:
        return evaluate_seniority(company, self.cfg)
