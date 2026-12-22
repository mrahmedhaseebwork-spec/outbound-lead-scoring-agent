"""Agent tool layer: completeness, idempotent tools, paid-source gating."""

from __future__ import annotations

import pytest

from conftest import AS_OF, make_company
from lead_scoring.adapters import Sources
from lead_scoring.agent import TOOL_SPECS, DeterministicAgent, ScoringTools, choose_agent
from lead_scoring.config import ScoringConfig
from lead_scoring.models import Company, SignalName, SignalStatus
from lead_scoring.signals import SignalRunner


def tools_for(
    companies: list[Company], sources: Sources, cfg: ScoringConfig, allow_paid: bool = True
) -> ScoringTools:
    runner = SignalRunner(sources, cfg, AS_OF, retry_base_delay=0.0)
    runner.allow_paid = allow_paid
    return ScoringTools(runner, companies)


BRIGHTLOOP = make_company(id="cmp-001", name="Brightloop", domain="brightloop.example")
OUTSIDER = make_company(
    id="out", domain="copperleaf-legal.example", industry="Legal", employee_count=40
)


def test_deterministic_agent_returns_every_signal(
    mock_sources: Sources, cfg: ScoringConfig
) -> None:
    results = DeterministicAgent(tools_for([BRIGHTLOOP], mock_sources, cfg)).score(BRIGHTLOOP)
    assert [r.signal for r in results] == list(SignalName)


def test_complete_fills_signals_the_agent_skipped(
    mock_sources: Sources, cfg: ScoringConfig
) -> None:
    tools = tools_for([BRIGHTLOOP], mock_sources, cfg)
    tools.run(SignalName.ICP_FIT, BRIGHTLOOP.id)  # an agent that stopped after one tool
    results = tools.complete(BRIGHTLOOP.id, "test")
    assert [r.signal for r in results] == list(SignalName)


def test_repeat_tool_calls_do_not_pay_twice(mock_sources: Sources, cfg: ScoringConfig) -> None:
    tools = tools_for([BRIGHTLOOP], mock_sources, cfg)
    for _ in range(3):
        tools.run(SignalName.FUNDING, BRIGHTLOOP.id)
    assert tools.runner.spent_usd == pytest.approx(cfg.costs.per_lookup_usd["funding"])


def test_paid_tools_skip_below_icp_gate(mock_sources: Sources, cfg: ScoringConfig) -> None:
    tools = tools_for([OUTSIDER], mock_sources, cfg)
    payload = tools.tool_payload(SignalName.ICP_FIT, OUTSIDER.id)
    assert payload["paid_checks_allowed"] is False
    funding = tools.run(SignalName.FUNDING, OUTSIDER.id)
    assert funding.status is SignalStatus.SKIPPED
    assert tools.runner.spent_usd == 0


def test_paid_tools_skip_without_approval(mock_sources: Sources, cfg: ScoringConfig) -> None:
    tools = tools_for([BRIGHTLOOP], mock_sources, cfg, allow_paid=False)
    assert tools.run(SignalName.FUNDING, BRIGHTLOOP.id).status is SignalStatus.SKIPPED
    paid_media = tools.run(SignalName.PAID_MEDIA, BRIGHTLOOP.id)
    assert paid_media.evidence["google"] == "not checked"
    assert tools.runner.spent_usd == 0


def test_tool_payload_has_no_score(mock_sources: Sources, cfg: ScoringConfig) -> None:
    payload = tools_for([BRIGHTLOOP], mock_sources, cfg).tool_payload(
        SignalName.HIRING, BRIGHTLOOP.id
    )
    assert set(payload) == {"signal", "status", "fired", "strength", "detail"}


def test_unknown_company_raises(mock_sources: Sources, cfg: ScoringConfig) -> None:
    with pytest.raises(KeyError):
        tools_for([], mock_sources, cfg).run(SignalName.ICP_FIT, "nope")


def test_auto_without_api_key_is_deterministic(
    mock_sources: Sources, cfg: ScoringConfig, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    assert choose_agent("auto", tools_for([], mock_sources, cfg)).name == "deterministic"


def test_claude_agent_builds_sdk_tool_server(mock_sources: Sources, cfg: ScoringConfig) -> None:
    pytest.importorskip("claude_agent_sdk")
    from lead_scoring.agent import ClaudeScoringAgent

    agent = ClaudeScoringAgent(tools_for([BRIGHTLOOP], mock_sources, cfg))
    options = agent._options()
    assert options.tools == []
    assert sorted(options.allowed_tools) == sorted(f"mcp__scoring__{n}" for n in TOOL_SPECS)
    assert agent.server["type"] == "sdk"
