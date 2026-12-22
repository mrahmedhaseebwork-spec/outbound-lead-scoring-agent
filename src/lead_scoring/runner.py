"""The scoring run: list → ICP pre-pass → cost guard → agent scoring → CRM → priority list."""

from __future__ import annotations

import json
import logging
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path
from typing import Literal

from lead_scoring.adapters import Sources, build_sources
from lead_scoring.adapters.hubspot import HubSpotSync, SyncResult
from lead_scoring.agent import ScoringTools, choose_agent
from lead_scoring.approval import Approver, Decision, MockApprover, TelegramApprover
from lead_scoring.checkpoint import StateStore, file_hash
from lead_scoring.config import ScoringConfig, env_str
from lead_scoring.cost_guard import Authorization, CostEstimate, CostGuard
from lead_scoring.logging_setup import run_id_var
from lead_scoring.models import Company, Score
from lead_scoring.output import write_csv, write_markdown
from lead_scoring.scoring import priority_order, score_company
from lead_scoring.signals import SignalRunner

log = logging.getLogger(__name__)


class SimulatedCrash(RuntimeError):
    """Raised by ``crash_after`` to demonstrate checkpoint recovery."""


@dataclass
class RunOptions:
    input_path: Path
    state_path: Path
    out_dir: Path
    mock_data: Path
    mode: Literal["mock", "real"] = "mock"
    agent: str = "auto"
    as_of: date = field(default_factory=date.today)
    dry_run: bool = True
    resume: bool = True
    approval: Literal["auto", "mock", "telegram"] = "auto"
    mock_decision: Decision = Decision.APPROVED
    crash_after: int | None = None
    retry_base_delay: float = 0.5


@dataclass
class RunSummary:
    run_id: str
    resumed: bool
    agent: str
    already_done: int
    scored_now: int
    estimate: CostEstimate
    authorization: Authorization
    spent_usd: float
    sync: SyncResult
    scores: list[Score]
    outputs: dict[str, str]


def load_companies(path: Path) -> list[Company]:
    raw = json.loads(path.read_text(encoding="utf-8"))
    companies = [Company.model_validate(c) for c in raw]
    ids = [c.id for c in companies]
    if len(ids) != len(set(ids)):
        raise ValueError(f"duplicate company ids in {path}")
    return companies


class NoApprovalChannel(MockApprover):
    """Real mode without Telegram: nobody can approve, so paid batches are refused."""

    channel = "no approval channel (set TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID)"

    def __init__(self, store: StateStore) -> None:
        super().__init__(store, Decision.REJECTED)


def build_approver(
    kind: str, store: StateStore, mock_decision: Decision, mode: str = "mock"
) -> Approver:
    """Telegram when configured. In real mode, never fall back to an auto-approving mock."""
    token, chat = env_str("TELEGRAM_BOT_TOKEN"), env_str("TELEGRAM_CHAT_ID")
    if kind == "telegram" or (kind == "auto" and token and chat):
        if not (token and chat):
            raise RuntimeError("Telegram approval needs TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID")
        ids = frozenset(
            int(x) for x in (env_str("TELEGRAM_APPROVER_IDS") or "").split(",") if x.strip()
        )
        if not ids:
            log.warning("TELEGRAM_APPROVER_IDS not set: anyone in the chat can approve spend")
        return TelegramApprover(token, chat, store, approver_ids=ids)
    if mode == "real" and kind == "auto":
        log.warning("real mode without Telegram: paid batches over the threshold are refused")
        return NoApprovalChannel(store)
    if mode == "real":
        log.warning("real mode with the mock approver", extra={"decision": mock_decision.value})
    return MockApprover(store, mock_decision)


def run(
    opts: RunOptions,
    cfg: ScoringConfig,
    *,
    sources: Sources | None = None,
    approver: Approver | None = None,
    progress: Callable[[str], None] = lambda _msg: None,
) -> RunSummary:
    companies = load_companies(opts.input_path)
    opts.out_dir.mkdir(parents=True, exist_ok=True)

    with StateStore(opts.state_path) as store:
        run_id, resumed = store.start_or_resume(
            file_hash(opts.input_path), cfg.fingerprint(), resume=opts.resume
        )
        run_id_var.set(run_id)
        done = store.completed_ids(run_id)
        pending = [c for c in companies if c.id not in done]
        log.info(
            "run started",
            extra={
                "resumed": resumed,
                "companies": len(companies),
                "already_done": len(done),
                "mode": opts.mode,
            },
        )
        progress(
            f"Run {run_id} ({'resumed' if resumed else 'new'}, {opts.mode} mode): "
            f"{len(companies)} companies, {len(done)} already scored, "
            f"{len(pending)} to score"
        )

        sources = sources or build_sources(
            opts.mode, mock_data=opts.mock_data, state_dir=opts.state_path.parent
        )
        runner = SignalRunner(
            sources,
            cfg,
            opts.as_of,
            retry_base_delay=opts.retry_base_delay,
            on_spend=lambda src, amt: store.record_spend(run_id, src, amt),
        )

        # Stage 1: free ICP pre-pass decides who is worth paid lookups.
        icp = {c.id: runner.check_icp(c) for c in pending}
        gated = [c for c in pending if runner.paid_allowed_for(icp[c.id])]
        progress(f"ICP pre-pass: {len(gated)}/{len(pending)} pass the gate for paid lookups")

        # Stage 2: cost guard before any paid call.
        approver = approver or build_approver(opts.approval, store, opts.mock_decision, opts.mode)
        guard = CostGuard(cfg.costs, approver, store, run_id)
        estimate = guard.estimate(gated)
        breakdown = ", ".join(f"{k} ${v:.2f}" for k, v in estimate.by_source.items()) or "none"
        progress(
            f"Cost estimate: ${estimate.total_usd:.2f} for {estimate.lookups} paid "
            f"lookups ({breakdown}); approval threshold "
            f"${cfg.costs.approval_threshold_usd:.2f}"
        )
        auth = guard.authorize(estimate)
        runner.allow_paid = auth.approved
        progress(
            f"Spend {'APPROVED' if auth.approved else 'NOT APPROVED'}: {auth.reason}"
            + ("" if auth.approved else " (paid signals will be skipped)")
        )

        # Stage 3: the agent gathers signals; code scores; each result is checkpointed.
        tools = ScoringTools(runner, pending, icp_cache=icp)
        agent = choose_agent(opts.agent, tools)
        progress(f"Scoring with the {agent.name} agent...")
        for index, company in enumerate(pending, 1):
            if opts.crash_after is not None and index > opts.crash_after:
                raise SimulatedCrash(f"simulated crash after {opts.crash_after} companies")
            signals = agent.score(company)
            score = score_company(company, signals, cfg)
            store.save_result(run_id, score)
            log.info(
                "company scored",
                extra={"company": company.id, "score": score.score, "tier": score.tier.value},
            )

        # Stage 4: CRM write-back over the full run (including resumed results).
        scores = priority_order(store.load_results(run_id))
        sync = HubSpotSync(
            sources.crm,
            store,
            dry_run=opts.dry_run,
            payload_path=opts.out_dir / "hubspot_payload.json",
        ).push(scores)

        # Stage 5: priority list.
        outputs = {
            "csv": str(write_csv(scores, opts.out_dir / "priority_list.csv")),
            "markdown": str(write_markdown(scores, opts.out_dir / "priority_list.md")),
        }
        store.finish_run(run_id)
        log.info(
            "run finished",
            extra={
                "scored_now": len(pending),
                "spent_usd": round(runner.spent_usd, 4),
                "crm_updated": sync.updated,
                "crm_to_update": sync.to_update,
            },
        )
        return RunSummary(
            run_id=run_id,
            resumed=resumed,
            agent=agent.name,
            already_done=len(done),
            scored_now=len(pending),
            estimate=estimate,
            authorization=auth,
            spent_usd=round(runner.spent_usd, 4),
            sync=sync,
            scores=scores,
            outputs=outputs,
        )
