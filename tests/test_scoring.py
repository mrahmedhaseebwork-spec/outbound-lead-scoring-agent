"""Scoring math, tier boundaries and the reason string."""

from __future__ import annotations

import pytest

from conftest import all_signals, make_company, signal
from lead_scoring.config import ScoringConfig
from lead_scoring.models import SignalName, SignalStatus, Tier
from lead_scoring.scoring import (
    assign_tier,
    build_reason,
    compute_score,
    priority_order,
    round_half_up,
    score_company,
)


def test_all_signals_full_strength_scores_100(cfg: ScoringConfig) -> None:
    full = {n.value: 1.0 for n in SignalName}
    assert compute_score(all_signals(**full), cfg) == 100


def test_no_signals_scores_0(cfg: ScoringConfig) -> None:
    assert compute_score(all_signals(), cfg) == 0


def test_weighted_sum(cfg: ScoringConfig) -> None:
    # 30*1 + 25*0.6 + 15*0.5 + 15*0 + 15*0.9 = 66.0 out of 100
    result = all_signals(icp_fit=1.0, paid_media=0.6, hiring=0.5, seniority=0.9)
    assert compute_score(result, cfg) == 66


def test_weights_are_normalised(cfg: ScoringConfig) -> None:
    doubled = cfg.model_copy(update={"weights": {k: v * 2 for k, v in cfg.weights.items()}})
    result = all_signals(icp_fit=1.0, paid_media=0.6)
    assert compute_score(result, cfg) == compute_score(result, doubled)


@pytest.mark.parametrize("value, expected", [(74.5, 75), (74.49, 74), (0.5, 1), (99.5, 100)])
def test_round_half_up(value: float, expected: int) -> None:
    assert round_half_up(value) == expected


def test_missing_signal_counts_zero_by_default(cfg: ScoringConfig) -> None:
    result = all_signals(icp_fit=1.0, paid_media=1.0, hiring=1.0, seniority=1.0)
    result[3] = signal(SignalName.FUNDING, 0.0, status=SignalStatus.SKIPPED)
    assert compute_score(result, cfg) == 85


def test_renormalize_policy_excludes_missing(cfg: ScoringConfig) -> None:
    renorm = cfg.model_copy(update={"missing_signal_policy": "renormalize"})
    result = all_signals(icp_fit=1.0, paid_media=1.0, hiring=1.0, seniority=1.0)
    result[3] = signal(SignalName.FUNDING, 0.0, status=SignalStatus.UNAVAILABLE)
    assert compute_score(result, renorm) == 100


def test_missing_signal_result_is_an_error(cfg: ScoringConfig) -> None:
    with pytest.raises(ValueError, match="missing signal results"):
        compute_score(all_signals()[:4], cfg)


FULL_ICP = signal(SignalName.ICP_FIT, 1.0)
PARTIAL_ICP = signal(SignalName.ICP_FIT, 0.8)


@pytest.mark.parametrize(
    "score, expected",
    [
        (100, Tier.A),
        (75, Tier.A),
        (74, Tier.B),
        (50, Tier.B),
        (49, Tier.C),
        (0, Tier.C),
    ],
)
def test_tier_boundaries(cfg: ScoringConfig, score: int, expected: Tier) -> None:
    assert assign_tier(score, FULL_ICP, cfg) == (expected, False)


def test_partial_icp_is_capped_at_tier_b(cfg: ScoringConfig) -> None:
    assert assign_tier(95, PARTIAL_ICP, cfg) == (Tier.B, True)


def test_cap_can_be_disabled(cfg: ScoringConfig) -> None:
    relaxed = cfg.model_copy(update={"tier_a_requires_full_icp": False})
    assert assign_tier(95, PARTIAL_ICP, relaxed) == (Tier.A, False)


def test_reason_names_fired_signals_only(cfg: ScoringConfig) -> None:
    results = all_signals(icp_fit=1.0, paid_media=1.0, hiring=0.0, seniority=0.9)
    reason = build_reason(73, Tier.B, results, capped=False)
    assert reason.startswith("B 73: ")
    assert "paid_media detail" in reason and "seniority detail" in reason
    assert "hiring detail" not in reason
    assert "\n" not in reason


def test_reason_explains_cap_and_gaps(cfg: ScoringConfig) -> None:
    results = all_signals(icp_fit=0.6, paid_media=1.0)
    results[0] = signal(SignalName.ICP_FIT, 0.6, detail="outside ICP on 90 emp")
    results[3] = signal(SignalName.FUNDING, 0.0, status=SignalStatus.SKIPPED)
    reason = build_reason(80, Tier.B, results, capped=True)
    assert "outside ICP on 90 emp" in reason
    assert "capped at B" in reason
    assert reason.endswith("not checked: funding")


def test_reason_when_nothing_fired(cfg: ScoringConfig) -> None:
    results = all_signals()
    results[0] = signal(SignalName.ICP_FIT, 0.2, detail="outside ICP on 40 emp")
    assert "no signals fired" in build_reason(6, Tier.C, results, capped=False)


def test_score_company_is_deterministic(cfg: ScoringConfig) -> None:
    company = make_company()
    results = all_signals(icp_fit=1.0, paid_media=0.6, hiring=1.0, seniority=0.85)
    first = score_company(company, results, cfg)
    second = score_company(company, list(reversed(results)), cfg)
    assert (first.score, first.tier, first.reason) == (second.score, second.tier, second.reason)
    assert first.fingerprint() == second.fingerprint()
    assert [s.signal for s in first.signals] == list(SignalName)


def test_priority_order(cfg: ScoringConfig) -> None:
    hi = score_company(
        make_company(id="a", name="Alpha"),
        all_signals(icp_fit=1, paid_media=1, hiring=1, funding=1, seniority=1),
        cfg,
    )
    capped = score_company(
        make_company(id="b", name="Beta"),
        all_signals(icp_fit=0.6, paid_media=1, hiring=1, funding=1, seniority=1),
        cfg,
    )
    low = score_company(make_company(id="c", name="Gamma"), all_signals(icp_fit=1), cfg)
    assert [s.company_id for s in priority_order([low, capped, hi])] == ["a", "b", "c"]
    assert capped.score > 75 and capped.tier is Tier.B
