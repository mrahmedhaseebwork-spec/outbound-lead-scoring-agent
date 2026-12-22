"""Priority list output: terminal table, CSV and Markdown."""

from __future__ import annotations

import csv
from collections.abc import Sequence
from pathlib import Path

from lead_scoring.models import Score, SignalName

SIGNAL_COLUMNS = [
    (SignalName.ICP_FIT, "ICP"),
    (SignalName.PAID_MEDIA, "Ads"),
    (SignalName.HIRING, "Hire"),
    (SignalName.FUNDING, "Fund"),
    (SignalName.SENIORITY, "DM"),
]


def _mark(score: Score, name: SignalName) -> str:
    result = score.signal(name)
    if result is None or result.status.value != "ok":
        return "-"
    return "✓" if result.fired else "·"


def render_table(scores: Sequence[Score], reason_width: int = 92) -> str:
    """Fixed-width table for the terminal. ✓ fired, · checked/not fired, - not checked."""
    headers = ["#", "Tier", "Score", "Company", *[h for _, h in SIGNAL_COLUMNS], "Reason"]
    rows = []
    for i, s in enumerate(scores, 1):
        reason = s.reason if len(s.reason) <= reason_width else s.reason[: reason_width - 1] + "…"
        rows.append(
            [
                str(i),
                s.tier.value,
                str(s.score),
                s.company_name,
                *[_mark(s, n) for n, _ in SIGNAL_COLUMNS],
                reason,
            ]
        )
    widths = [
        max(len(headers[c]), *(len(r[c]) for r in rows)) if rows else len(headers[c])
        for c in range(len(headers))
    ]
    right = {0, 2}

    def line(cells: list[str]) -> str:
        return " | ".join(
            c.rjust(widths[i]) if i in right else c.ljust(widths[i]) for i, c in enumerate(cells)
        ).rstrip()

    sep = "-+-".join("-" * w for w in widths)
    return "\n".join([line(headers), sep, *(line(r) for r in rows)])


CSV_FIELDS = [
    "rank",
    "tier",
    "score",
    "company",
    "domain",
    "hubspot_id",
    "reason",
    "icp_fit",
    "paid_media",
    "hiring",
    "funding",
    "seniority",
    "scored_at",
    "config_hash",
]


def write_csv(scores: Sequence[Score], path: str | Path) -> Path:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=CSV_FIELDS)
        writer.writeheader()
        for i, s in enumerate(scores, 1):
            row: dict[str, object] = {
                "rank": i,
                "tier": s.tier.value,
                "score": s.score,
                "company": s.company_name,
                "domain": s.domain,
                "hubspot_id": s.hubspot_id or "",
                "reason": s.reason,
                "scored_at": s.scored_at.isoformat(timespec="seconds"),
                "config_hash": s.config_hash,
            }
            for sig in s.signals:
                row[sig.signal.value] = (
                    f"{sig.strength:.2f}" if sig.status.value == "ok" else sig.status.value
                )
            writer.writerow(row)
    return path


def render_markdown(scores: Sequence[Score], title: str = "Outbound priority list") -> str:
    tiers = {t: sum(1 for s in scores if s.tier.value == t) for t in "ABC"}
    lines = [
        f"# {title}",
        "",
        f"{len(scores)} companies · Tier A: {tiers['A']} · Tier B: {tiers['B']} · "
        f"Tier C: {tiers['C']}",
        "",
        "✓ signal fired · `·` checked, did not fire · `-` not checked",
        "",
        "| # | Tier | Score | Company | ICP | Ads | Hire | Fund | DM | Reason |",
        "|--:|:----:|------:|---------|:---:|:---:|:----:|:----:|:--:|--------|",
    ]
    for i, s in enumerate(scores, 1):
        marks = " | ".join(_mark(s, n).replace("·", "`·`") for n, _ in SIGNAL_COLUMNS)
        reason = s.reason.replace("|", "\\|")
        lines.append(
            f"| {i} | **{s.tier.value}** | {s.score} | {s.company_name} | {marks} | {reason} |"
        )
    return "\n".join(lines) + "\n"


def write_markdown(scores: Sequence[Score], path: str | Path) -> Path:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(render_markdown(scores), encoding="utf-8")
    return path
