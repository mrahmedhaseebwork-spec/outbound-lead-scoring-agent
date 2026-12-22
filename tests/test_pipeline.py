"""End-to-end mock runs: checkpoint resume, spend gate, committed sample output."""

from __future__ import annotations

import csv
from pathlib import Path

import pytest

from conftest import AS_OF, REPO
from lead_scoring.approval import Decision
from lead_scoring.checkpoint import StateStore
from lead_scoring.config import ScoringConfig
from lead_scoring.models import SignalName, SignalStatus, Tier
from lead_scoring.runner import RunOptions, SimulatedCrash, run


def options(tmp_path: Path, **overrides: object) -> RunOptions:
    opts = RunOptions(
        input_path=REPO / "data/sample_companies.json",
        state_path=tmp_path / "state.db",
        out_dir=tmp_path / "out",
        mock_data=REPO / "data/mock_sources.json",
        mode="mock",
        agent="deterministic",
        as_of=AS_OF,
        approval="mock",
        retry_base_delay=0.0,
    )
    for key, value in overrides.items():
        setattr(opts, key, value)
    return opts


def test_full_mock_run(cfg: ScoringConfig, tmp_path: Path) -> None:
    summary = run(options(tmp_path), cfg)
    tiers = [s.tier for s in summary.scores]
    assert len(tiers) == 25
    assert (tiers.count(Tier.A), tiers.count(Tier.B), tiers.count(Tier.C)) == (7, 9, 9)
    assert summary.authorization.approved and summary.estimate.total_usd > 1.0
    assert summary.sync.dry_run and summary.sync.to_update == 23
    assert Path(summary.outputs["csv"]).exists()


def test_matches_committed_sample_output(cfg: ScoringConfig, tmp_path: Path) -> None:
    """The committed data/sample_output.csv must be what the code actually produces."""
    summary = run(options(tmp_path), cfg)
    with (REPO / "data/sample_output.csv").open(encoding="utf-8") as handle:
        committed = [
            (r["company"], r["tier"], int(r["score"]), r["reason"]) for r in csv.DictReader(handle)
        ]
    produced = [(s.company_name, s.tier.value, s.score, s.reason) for s in summary.scores]
    assert produced == committed


def test_crash_then_resume_scores_each_company_once(cfg: ScoringConfig, tmp_path: Path) -> None:
    with pytest.raises(SimulatedCrash):
        run(options(tmp_path, crash_after=10), cfg)
    with StateStore(tmp_path / "state.db") as store:
        assert len(store.completed_ids(store.runs()[0]["run_id"])) == 10

    resumed = run(options(tmp_path), cfg)
    assert resumed.resumed and resumed.already_done == 10 and resumed.scored_now == 15
    assert len(resumed.scores) == 25


def test_fresh_flag_ignores_unfinished_run(cfg: ScoringConfig, tmp_path: Path) -> None:
    with pytest.raises(SimulatedCrash):
        run(options(tmp_path, crash_after=5), cfg)
    fresh = run(options(tmp_path, resume=False), cfg)
    assert not fresh.resumed and fresh.scored_now == 25


def test_rejected_spend_skips_paid_signals(cfg: ScoringConfig, tmp_path: Path) -> None:
    summary = run(options(tmp_path, mock_decision=Decision.REJECTED), cfg)
    assert not summary.authorization.approved
    assert summary.spent_usd == 0
    for score in summary.scores:
        funding = score.signal(SignalName.FUNDING)
        assert funding is not None and funding.status is SignalStatus.SKIPPED
        assert "not checked" in score.reason


def test_non_dry_run_is_idempotent_across_runs(cfg: ScoringConfig, tmp_path: Path) -> None:
    first = run(options(tmp_path, dry_run=False, resume=False), cfg)
    second = run(options(tmp_path, dry_run=False, resume=False), cfg)
    assert first.sync.updated == 23
    assert second.sync.updated == 0 and second.sync.unchanged == 23
