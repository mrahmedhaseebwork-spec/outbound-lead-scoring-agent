"""Cost guard: estimate paid lookups before a batch runs, and get approval if needed.

Decision order:
1. Nothing paid in the batch  -> run.
2. Today's spend + estimate would exceed the daily budget -> refuse, no override.
3. Estimate at or below the approval threshold -> run.
4. Otherwise ask a human (Telegram). Approve -> run. Reject or timeout -> do not spend.

"Do not spend" never stops the run: paid signals are skipped and scored as missing.
"""

from __future__ import annotations

import logging
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import date

from lead_scoring.approval import ApprovalRequest, Approver, Decision
from lead_scoring.checkpoint import StateStore
from lead_scoring.config import CostConfig
from lead_scoring.models import Company
from lead_scoring.signals import PAID_SOURCES

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class CostEstimate:
    companies: int
    lookups: int
    total_usd: float
    by_source: dict[str, float] = field(default_factory=dict)


@dataclass(frozen=True)
class Authorization:
    approved: bool
    reason: str
    decision: Decision | None = None


class CostGuard:
    def __init__(
        self,
        cfg: CostConfig,
        approver: Approver,
        store: StateStore,
        run_id: str,
        *,
        today: date | None = None,
    ) -> None:
        self.cfg = cfg
        self.approver = approver
        self.store = store
        self.run_id = run_id
        self.today = today or date.today()

    def estimate(self, companies: Iterable[Company]) -> CostEstimate:
        """Worst-case cost of every paid lookup for ``companies``."""
        companies = list(companies)
        by_source = {
            source: round(len(companies) * self.cfg.per_lookup_usd.get(source, 0.0), 4)
            for source in PAID_SOURCES
            if self.cfg.per_lookup_usd.get(source, 0.0) > 0
        }
        lookups = len(companies) * len(by_source)
        return CostEstimate(len(companies), lookups, round(sum(by_source.values()), 4), by_source)

    def authorize(self, estimate: CostEstimate) -> Authorization:
        if estimate.total_usd <= 0:
            return Authorization(True, "no paid lookups in this batch")

        spent = self.store.spent_on(self.today)
        if spent + estimate.total_usd > self.cfg.daily_budget_usd:
            reason = (
                f"daily budget ${self.cfg.daily_budget_usd:.2f} would be exceeded "
                f"(spent ${spent:.2f} + estimate ${estimate.total_usd:.2f})"
            )
            log.warning("paid batch refused", extra={"reason": reason})
            return Authorization(False, reason)

        if estimate.total_usd <= self.cfg.approval_threshold_usd:
            return Authorization(
                True,
                f"${estimate.total_usd:.2f} is within the "
                f"${self.cfg.approval_threshold_usd:.2f} auto-approve limit",
            )

        breakdown = ", ".join(f"{k} ${v:.2f}" for k, v in estimate.by_source.items())
        request = ApprovalRequest(
            key=f"{self.run_id}:paid-batch",
            title=f"paid lookups for {estimate.companies} companies",
            body=(
                f"Run {self.run_id}\n{estimate.lookups} paid lookups ({breakdown}).\n"
                f"Spent today so far: ${spent:.2f} of ${self.cfg.daily_budget_usd:.2f}."
            ),
            amount_usd=estimate.total_usd,
        )
        log.info(
            "requesting spend approval",
            extra={"amount_usd": estimate.total_usd, "channel": self.approver.channel},
        )
        decision = self.approver.request(request, self.cfg.approval_timeout_seconds)
        if decision is Decision.APPROVED:
            return Authorization(True, f"approved via {self.approver.channel}", decision)
        reason = (
            "approval timed out: defaulting to do not spend"
            if decision is Decision.TIMEOUT
            else f"rejected via {self.approver.channel}"
        )
        return Authorization(False, reason, decision)
