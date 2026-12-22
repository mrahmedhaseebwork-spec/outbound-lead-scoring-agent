"""Shared fixtures. Everything here is offline."""

from __future__ import annotations

from datetime import date
from pathlib import Path
from typing import Any

import pytest

from lead_scoring.adapters import Sources, build_sources
from lead_scoring.checkpoint import StateStore
from lead_scoring.config import DEFAULT_CONFIG, ScoringConfig, load_config
from lead_scoring.models import (
    Company,
    Contact,
    SignalName,
    SignalResult,
    SignalStatus,
)

REPO = Path(__file__).resolve().parents[1]
AS_OF = date(2026, 12, 15)


@pytest.fixture
def cfg() -> ScoringConfig:
    return load_config(DEFAULT_CONFIG)


@pytest.fixture
def store(tmp_path: Path) -> StateStore:
    with StateStore(tmp_path / "state.db") as s:
        yield s


@pytest.fixture
def mock_sources(tmp_path: Path) -> Sources:
    return build_sources("mock", mock_data=REPO / "data/mock_sources.json", state_dir=tmp_path)


def make_company(**overrides: Any) -> Company:
    data: dict[str, Any] = {
        "id": "c1",
        "name": "Testco",
        "domain": "testco.example",
        "industry": "SaaS",
        "employee_count": 500,
        "country": "US",
        "hubspot_id": "h1",
        "contacts": [Contact(name="Ana Lee", title="VP Marketing")],
    }
    data.update(overrides)
    return Company.model_validate(data)


def signal(
    name: SignalName,
    strength: float,
    *,
    status: SignalStatus = SignalStatus.OK,
    detail: str | None = None,
) -> SignalResult:
    return SignalResult(
        signal=name,
        strength=strength,
        status=status,
        fired=status == SignalStatus.OK and strength >= 0.5,
        detail=detail if detail is not None else f"{name.value} detail",
    )


def all_signals(**strengths: float) -> list[SignalResult]:
    """One result per signal; unspecified signals have strength 0."""
    return [signal(n, strengths.get(n.value, 0.0)) for n in SignalName]
