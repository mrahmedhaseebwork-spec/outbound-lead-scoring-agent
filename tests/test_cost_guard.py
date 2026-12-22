"""Cost guard: thresholds, daily budget, approval and its safe default."""

from __future__ import annotations

from datetime import date

import pytest

from conftest import make_company
from lead_scoring.approval import ApprovalRequest, Approver, Decision, MockApprover
from lead_scoring.checkpoint import StateStore
from lead_scoring.config import ScoringConfig
from lead_scoring.cost_guard import CostGuard

COMPANIES = [make_company(id=f"c{i}") for i in range(20)]  # 20 × (0.015 + 0.08) = $1.90


class CountingApprover(Approver):
    channel = "test"

    def __init__(self, store: StateStore, decision: Decision) -> None:
        super().__init__(store)
        self.decision = decision
        self.requests: list[ApprovalRequest] = []

    def request(self, req: ApprovalRequest, timeout_s: int) -> Decision:
        self.requests.append(req)
        return self.decision


def guard(cfg: ScoringConfig, store: StateStore, approver: Approver) -> CostGuard:
    return CostGuard(cfg.costs, approver, store, "run-1", today=date(2026, 12, 15))


def test_estimate(cfg: ScoringConfig, store: StateStore) -> None:
    est = guard(cfg, store, CountingApprover(store, Decision.APPROVED)).estimate(COMPANIES)
    assert est.by_source == {"google_ads": 0.3, "funding": 1.6}
    assert est.total_usd == 1.9 and est.lookups == 40 and est.companies == 20


def test_under_threshold_auto_approves(cfg: ScoringConfig, store: StateStore) -> None:
    approver = CountingApprover(store, Decision.REJECTED)
    g = guard(cfg, store, approver)
    auth = g.authorize(g.estimate(COMPANIES[:5]))  # $0.475
    assert auth.approved and not approver.requests


def test_over_threshold_asks_and_respects_approval(cfg: ScoringConfig, store: StateStore) -> None:
    approver = CountingApprover(store, Decision.APPROVED)
    g = guard(cfg, store, approver)
    auth = g.authorize(g.estimate(COMPANIES))
    assert auth.approved and len(approver.requests) == 1
    assert approver.requests[0].amount_usd == 1.9


def test_rejection_means_no_spend(cfg: ScoringConfig, store: StateStore) -> None:
    g = guard(cfg, store, CountingApprover(store, Decision.REJECTED))
    assert not g.authorize(g.estimate(COMPANIES)).approved


def test_timeout_defaults_to_no_spend(cfg: ScoringConfig, store: StateStore) -> None:
    g = guard(cfg, store, CountingApprover(store, Decision.TIMEOUT))
    auth = g.authorize(g.estimate(COMPANIES))
    assert not auth.approved and "do not spend" in auth.reason


def test_daily_budget_refuses_without_asking(cfg: ScoringConfig, store: StateStore) -> None:
    store.record_spend("earlier-run", "funding", 9.0)
    approver = CountingApprover(store, Decision.APPROVED)
    g = CostGuard(cfg.costs, approver, store, "run-1")
    auth = g.authorize(g.estimate(COMPANIES))
    assert not auth.approved and "daily budget" in auth.reason and not approver.requests


def test_zero_cost_needs_no_approval(cfg: ScoringConfig, store: StateStore) -> None:
    free = cfg.costs.model_copy(update={"per_lookup_usd": {"google_ads": 0, "funding": 0}})
    approver = CountingApprover(store, Decision.REJECTED)
    g = CostGuard(free, approver, store, "run-1")
    assert g.authorize(g.estimate(COMPANIES)).approved and not approver.requests


def test_decision_is_reused_on_resume(cfg: ScoringConfig, store: StateStore) -> None:
    approver = MockApprover(store, Decision.APPROVED)
    for _ in range(3):
        g = guard(cfg, store, approver)
        assert g.authorize(g.estimate(COMPANIES)).approved
    assert approver.calls == 1
    assert store.get_approval("run-1:paid-batch")["status"] == "approved"


def test_real_mode_without_telegram_never_auto_approves(
    cfg: ScoringConfig, store: StateStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    from lead_scoring.runner import NoApprovalChannel, build_approver

    monkeypatch.delenv("TELEGRAM_BOT_TOKEN", raising=False)
    monkeypatch.delenv("TELEGRAM_CHAT_ID", raising=False)
    approver = build_approver("auto", store, Decision.APPROVED, mode="real")
    assert isinstance(approver, NoApprovalChannel)
    g = CostGuard(cfg.costs, approver, store, "run-1")
    assert not g.authorize(g.estimate(COMPANIES)).approved
    assert isinstance(build_approver("auto", store, Decision.APPROVED, mode="mock"), MockApprover)
