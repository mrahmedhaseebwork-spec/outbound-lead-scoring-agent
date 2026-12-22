"""CRM write-back: dry run, idempotency, batching, rate limits."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from conftest import all_signals, make_company
from fakes import FakeResponse, FakeSession
from lead_scoring.adapters.hubspot import (
    BATCH_SIZE,
    CRMWriter,
    HubSpotSync,
    MockHubSpotWriter,
    RealHubSpotWriter,
)
from lead_scoring.checkpoint import StateStore
from lead_scoring.config import ScoringConfig
from lead_scoring.models import Score
from lead_scoring.retry import TransientSourceError
from lead_scoring.scoring import score_company


def scores(cfg: ScoringConfig, n: int, strength: float = 1.0) -> list[Score]:
    return [
        score_company(
            make_company(id=f"c{i}", hubspot_id=f"h{i}"),
            all_signals(icp_fit=1, paid_media=strength),
            cfg,
        )
        for i in range(n)
    ]


def test_dry_run_writes_nothing_but_saves_payload(
    cfg: ScoringConfig, store: StateStore, tmp_path: Path
) -> None:
    writer = MockHubSpotWriter(tmp_path / "crm.json")
    result = HubSpotSync(writer, store, payload_path=tmp_path / "p.json").push(scores(cfg, 3))
    assert result.dry_run and result.to_update == 3 and result.updated == 0
    assert writer.update_calls == 0 and not (tmp_path / "crm.json").exists()
    assert (tmp_path / "p.json").exists()


def test_second_identical_push_is_a_noop(
    cfg: ScoringConfig, store: StateStore, tmp_path: Path
) -> None:
    writer = MockHubSpotWriter(tmp_path / "crm.json")
    first = HubSpotSync(writer, store, dry_run=False).push(scores(cfg, 5))
    second = HubSpotSync(writer, store, dry_run=False).push(scores(cfg, 5))
    assert first.updated == 5
    assert second.updated == 0 and second.unchanged == 5 and writer.update_calls == 1


def test_changed_scores_are_written_again(
    cfg: ScoringConfig, store: StateStore, tmp_path: Path
) -> None:
    writer = MockHubSpotWriter(tmp_path / "crm.json")
    HubSpotSync(writer, store, dry_run=False).push(scores(cfg, 2, strength=1.0))
    result = HubSpotSync(writer, store, dry_run=False).push(scores(cfg, 2, strength=0.6))
    assert result.updated == 2


def test_timestamp_alone_does_not_trigger_write(
    cfg: ScoringConfig, store: StateStore, tmp_path: Path
) -> None:
    writer = MockHubSpotWriter(tmp_path / "crm.json")
    batch = scores(cfg, 1)
    HubSpotSync(writer, store, dry_run=False).push(batch)
    later = [batch[0].model_copy(update={"scored_at": datetime(2030, 1, 1, tzinfo=UTC)})]
    assert HubSpotSync(writer, store, dry_run=False).push(later).updated == 0


def test_companies_without_crm_id_are_skipped(
    cfg: ScoringConfig, store: StateStore, tmp_path: Path
) -> None:
    batch = [
        *scores(cfg, 2),
        score_company(make_company(id="x", hubspot_id=None), all_signals(icp_fit=1), cfg),
    ]
    result = HubSpotSync(MockHubSpotWriter(tmp_path / "c.json"), store, dry_run=False).push(batch)
    assert result.updated == 2 and result.skipped_no_crm_id == 1


def test_large_pushes_are_batched(cfg: ScoringConfig, store: StateStore, tmp_path: Path) -> None:
    writer = MockHubSpotWriter(tmp_path / "crm.json")
    result = HubSpotSync(writer, store, dry_run=False).push(scores(cfg, 250))
    assert result.updated == 250 and writer.update_calls == 3


class FailingReadWriter(MockHubSpotWriter):
    def read(self, ids: list[str]) -> dict[str, dict[str, Any]]:
        raise TransientSourceError("CRM read down")


def test_ledger_fallback_keeps_idempotency(
    cfg: ScoringConfig, store: StateStore, tmp_path: Path
) -> None:
    good = MockHubSpotWriter(tmp_path / "crm.json")
    HubSpotSync(good, store, dry_run=False).push(scores(cfg, 3))
    broken: CRMWriter = FailingReadWriter(tmp_path / "crm.json")
    result = HubSpotSync(broken, store, dry_run=False).push(scores(cfg, 3))
    assert result.unchanged == 3 and result.updated == 0


def test_real_writer_retries_429_with_retry_after(monkeypatch: pytest.MonkeyPatch) -> None:
    sleeps: list[float] = []
    monkeypatch.setattr("lead_scoring.retry.time.sleep", sleeps.append)
    responses = [
        FakeResponse(429, {"message": "rate limited"}, {"Retry-After": "2"}),
        FakeResponse(200, {"results": [{"id": "h1"}]}),
    ]
    session = FakeSession(lambda m, u, kw: responses.pop(0))
    writer = RealHubSpotWriter("tok", rate_per_sec=1000, session=session)
    assert writer.batch_update([{"id": "h1", "properties": {"lead_tier": "A"}}]) == 1
    assert sleeps == [2.0]
    _method, url, kwargs = session.calls[-1]
    assert url.endswith("/crm/v3/objects/companies/batch/update")
    assert kwargs["json"]["inputs"][0]["id"] == "h1"


def test_real_writer_reads_in_chunks() -> None:
    def handler(method: str, url: str, kw: dict[str, Any]) -> FakeResponse:
        ids = [i["id"] for i in kw["json"]["inputs"]]
        assert len(ids) <= BATCH_SIZE
        return FakeResponse(
            200, {"results": [{"id": i, "properties": {"lead_tier": "B"}} for i in ids]}
        )

    session = FakeSession(handler)
    found = RealHubSpotWriter("tok", rate_per_sec=1000, session=session).read(
        [str(i) for i in range(150)]
    )
    assert len(found) == 150 and len(session.calls) == 2
