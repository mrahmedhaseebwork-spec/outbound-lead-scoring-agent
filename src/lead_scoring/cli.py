"""Command-line interface.

lead-scoring score --mode mock            # full run against mock sources
lead-scoring score --mode real --no-dry-run
lead-scoring status                       # recent runs and approvals
lead-scoring ensure-hubspot-properties    # create the custom CRM properties
"""

from __future__ import annotations

import argparse
import logging
import os
import sys
from datetime import date
from pathlib import Path

from dotenv import load_dotenv

from lead_scoring.approval import Decision
from lead_scoring.checkpoint import StateStore
from lead_scoring.config import DEFAULT_CONFIG, REPO_ROOT, ConfigError, env_flag, load_config
from lead_scoring.logging_setup import setup_logging
from lead_scoring.output import render_table
from lead_scoring.runner import RunOptions, SimulatedCrash, run

log = logging.getLogger("lead_scoring.cli")


def _parser() -> argparse.ArgumentParser:
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--config", type=Path, default=DEFAULT_CONFIG)
    common.add_argument(
        "--state", type=Path, default=Path(os.getenv("LS_STATE_PATH", REPO_ROOT / "state/state.db"))
    )
    common.add_argument("--log-level", default=os.getenv("LOG_LEVEL", "INFO"))
    common.add_argument("--log-file", type=Path, default=os.getenv("LOG_FILE") or None)

    parser = argparse.ArgumentParser(
        prog="lead-scoring",
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    sub = parser.add_subparsers(dest="command", required=True)

    score = sub.add_parser("score", parents=[common], help="score companies and write tiers back")
    score.add_argument("--input", type=Path, default=REPO_ROOT / "data/sample_companies.json")
    score.add_argument("--mock-data", type=Path, default=REPO_ROOT / "data/mock_sources.json")
    score.add_argument("--out", type=Path, default=REPO_ROOT / "out")
    score.add_argument("--mode", choices=["mock", "real"], default=os.getenv("LS_MODE", "mock"))
    score.add_argument(
        "--agent",
        choices=["auto", "claude", "deterministic"],
        default=os.getenv("LS_AGENT", "auto"),
    )
    score.add_argument(
        "--approval",
        choices=["auto", "mock", "telegram"],
        default="auto",
        help="auto: Telegram if configured, otherwise mock",
    )
    score.add_argument(
        "--mock-decision",
        choices=[d.value for d in Decision],
        default=os.getenv("MOCK_APPROVAL_DECISION", "approved"),
        help="answer the mock approver gives",
    )
    score.add_argument(
        "--as-of",
        type=date.fromisoformat,
        default=None,
        help="reference date for funding recency (default: today)",
    )
    dry = score.add_mutually_exclusive_group()
    dry.add_argument(
        "--dry-run",
        dest="dry_run",
        action="store_true",
        default=None,
        help="do not write to the CRM (default)",
    )
    dry.add_argument(
        "--no-dry-run", dest="dry_run", action="store_false", help="write tiers to the CRM"
    )
    score.add_argument("--fresh", action="store_true", help="ignore any unfinished run")
    score.add_argument("--crash-after", type=int, default=None, help=argparse.SUPPRESS)

    sub.add_parser("status", parents=[common], help="show recent runs and approvals")
    sub.add_parser(
        "ensure-hubspot-properties",
        parents=[common],
        help="create custom HubSpot company properties",
    )
    return parser


def _cmd_score(args: argparse.Namespace) -> int:
    cfg = load_config(args.config)
    dry_run = args.dry_run if args.dry_run is not None else env_flag("HUBSPOT_DRY_RUN", True)
    opts = RunOptions(
        input_path=args.input,
        state_path=args.state,
        out_dir=args.out,
        mock_data=args.mock_data,
        mode=args.mode,
        agent=args.agent,
        as_of=args.as_of or date.today(),
        dry_run=dry_run,
        resume=not args.fresh,
        approval=args.approval,
        mock_decision=Decision(args.mock_decision),
        crash_after=args.crash_after,
        retry_base_delay=0.01 if args.mode == "mock" else 0.5,
    )
    try:
        summary = run(opts, cfg, progress=lambda m: print(f"• {m}", flush=True))
    except SimulatedCrash as exc:
        print(f"✗ {exc}. Re-run the same command to resume from the checkpoint.")
        return 3

    tiers = {t: sum(1 for s in summary.scores if s.tier.value == t) for t in "ABC"}
    sync = summary.sync
    crm = (
        f"DRY RUN: {sync.to_update} would be updated"
        if sync.dry_run
        else f"{sync.updated} updated, {sync.failed} failed"
    )
    print(
        f"• CRM write-back: {crm}, {sync.unchanged} unchanged, "
        f"{sync.skipped_no_crm_id} without a HubSpot id"
    )
    print(f"• Paid lookups made: ${summary.spent_usd:.2f}\n")
    print(render_table(summary.scores))
    print(
        f"\nTier A: {tiers['A']}  Tier B: {tiers['B']}  Tier C: {tiers['C']}  "
        f"(✓ fired · checked, did not fire - not checked)"
    )
    print(f"Priority list: {summary.outputs['csv']}")
    print(f"               {summary.outputs['markdown']}")
    if sync.payload_path:
        print(f"CRM payload:   {sync.payload_path}")
    return 0


def _cmd_status(args: argparse.Namespace) -> int:
    with StateStore(args.state) as store:
        print("Recent runs:")
        for row in store.runs():
            print(
                f"  {row['run_id']}  {row['status']:<9}  scored={row['scored']}  "
                f"started={row['started_at']}"
            )
        print("\nApprovals:")
        for row in store.approvals()[:10]:
            print(
                f"  {row['key']}  {row['status']:<8}  ${row['amount_usd']:.2f}  "
                f"via {row['channel']}  by={row['decided_by'] or '-'}"
            )
    return 0


def _cmd_ensure_properties() -> int:
    from lead_scoring.adapters.hubspot import RealHubSpotWriter
    from lead_scoring.config import env_str

    token = env_str("HUBSPOT_PRIVATE_APP_TOKEN")
    if not token:
        print("Set HUBSPOT_PRIVATE_APP_TOKEN first.", file=sys.stderr)
        return 2
    created = RealHubSpotWriter(token).ensure_properties()
    print(f"Created: {', '.join(created) or 'nothing (all properties exist)'}")
    return 0


def main(argv: list[str] | None = None) -> int:
    load_dotenv(REPO_ROOT / "config" / ".env", override=False)
    args = _parser().parse_args(argv)
    setup_logging(args.log_level, args.log_file)
    try:
        if args.command == "score":
            return _cmd_score(args)
        if args.command == "status":
            return _cmd_status(args)
        return _cmd_ensure_properties()
    except ConfigError as exc:
        log.error("configuration error", extra={"error": str(exc)})
        print(f"Configuration error: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
