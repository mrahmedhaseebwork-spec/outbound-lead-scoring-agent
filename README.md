# outbound-lead-scoring-agent

A Claude Agent SDK agent that scores B2B companies for a performance-marketing
consultancy's outbound campaign. It gives every company a 0–100 score, a tier
(A/B/C) and a one-line reason, writes them to HubSpot, and asks a human on
Telegram before spending money on paid data. It runs unattended on a Linux VPS.

**Runs end to end in mock mode with no API keys and no paid services.**
Real API paths are implemented behind `--mode real`.

```bash
git clone <this repo> && cd outbound-lead-scoring-agent
make demo        # creates .venv, installs, scores 25 fake companies (~30 s)
make test        # 131 offline tests
```

## What it does

For each company in the list it checks five signals, weights them from
`config/scoring.yaml`, and produces a score, a tier and a reason:

| # | Signal | Source | Cost |
|---|---|---|---|
| 1 | **ICP fit**: 100–2,000 employees; apps, marketplaces, e-commerce, lead gen or SaaS; US, UK, EU or AU | company record | free |
| 2 | **Active paid media**: live ads now | Meta Ad Library + Google Ads Transparency Center | Meta free, Google paid |
| 3 | **Hiring for marketing roles** | public careers boards (Greenhouse, Lever, Ashby) | free |
| 4 | **Recent funding**: last 18 months | funding database (Crunchbase-style) | paid |
| 5 | **Contact seniority**: CMO, VP Marketing, Head of Growth, Head of Performance | contacts on file | free |

Then it:

1. **Gates spend.** Before any paid lookup, it estimates the batch cost. Above
   the threshold, it sends a Telegram message with Approve / Reject buttons and
   waits. No answer by the deadline means **do not spend**.
2. **Writes to HubSpot.** It writes `lead_tier`, `lead_score`,
   `lead_score_reason` and `lead_scored_at`. Writes are batched, idempotent and
   rate-limited. **Dry run is on by default.**
3. **Outputs a priority list**: tier A first, as CSV and Markdown.
4. **Checkpoints.** Each scored company is saved straight away, so a crashed run
   resumes where it stopped.

## Architecture

```mermaid
flowchart LR
    L[Company list<br/>JSON / CRM export] --> P[ICP pre-pass<br/>free]
    P --> CG{Cost guard<br/>estimate paid lookups}
    CG -- under threshold --> AG
    CG -- over threshold --> TG[Telegram<br/>Approve / Reject]
    TG -- approved --> AG
    TG -- rejected / timeout --> NP[Paid signals skipped]
    NP --> AG
    CG -- over daily budget --> NP

    subgraph AG[Claude Agent SDK loop, per company]
      direction TB
      T1[check_icp_fit] --> T2[check_contacts]
      T2 --> T3[check_hiring]
      T3 --> T4[check_paid_media]
      T4 --> T5[check_funding]
    end

    AG -- SignalResults --> S[scoring.py<br/>weights, tiers, reason]
    S --> CK[(SQLite checkpoint)]
    CK --> HS[HubSpot batch update<br/>dry run by default]
    CK --> OUT[Priority list<br/>CSV + Markdown]

    subgraph SRC[Adapters: Mock or Real]
      M[Meta Ad Library] --- G[Google Ads Transparency]
      H[Careers boards] --- F[Funding DB]
    end
    AG -.-> SRC
```

See [ARCHITECTURE.md](ARCHITECTURE.md) for the data flow, failure modes and
recovery, and [RUNBOOK.md](RUNBOOK.md) for operations.

## 60-second quickstart

Needs Python 3.11+ and `make`. Nothing else.

```bash
make demo                 # full mock run, prints the table below
make demo-resume          # crashes after 10 companies, then resumes from the checkpoint
make demo-reject          # the approver says no: paid signals skipped, $0 spent
make test                 # pytest, fully offline
make lint                 # ruff + mypy --strict
```

If your default `python3` is older, use `make demo PYTHON=python3.11`.

Demo output (abridged; the full table is below):

```text
• Run 20261222T133010Z-aa9e4c (new, mock mode): 25 companies, 0 already scored, 25 to score
• ICP pre-pass: 22/25 pass the gate for paid lookups
• Cost estimate: $2.09 for 44 paid lookups (google_ads $0.33, funding $1.76); approval threshold $1.00
• Spend APPROVED: approved via mock
• Scoring with the deterministic agent...
• CRM write-back: DRY RUN: 23 would be updated, 0 unchanged, 2 without a HubSpot id
• Paid lookups made: $2.09

 # | Tier | Score | Company               | ICP | Ads | Hire | Fund | DM | Reason
---+------+-------+-----------------------+-----+-----+------+------+----+------------------------------
 1 | A    |    99 | Brightloop            | ✓   | ✓   | ✓    | ✓    | ✓  | A 99: ICP fit (SaaS, 420 emp…
 7 | A    |    75 | Leadharbor            | ✓   | ✓   | ✓    | ·    | ✓  | A 75: ICP fit (lead gen, 260…
 8 | B    |    88 | Orbitcart             | ·   | ✓   | ✓    | ✓    | ✓  | B 88: outside ICP on 90 emp;…
25 | C    |    21 | Copperleaf Legal      | ·   | ✓   | ·    | -    | ·  | C 21: outside ICP on 60 emp,…

Tier A: 7  Tier B: 9  Tier C: 9
```

## Sample output

From [`data/sample_output.md`](data/sample_output.md), which the test suite checks
against a fresh run. ✓ fired · `·` checked, did not fire · `-` not checked.

| # | Tier | Score | Company | ICP | Ads | Hire | Fund | DM | Reason |
|--:|:----:|------:|---------|:---:|:---:|:----:|:----:|:--:|--------|
| 1 | **A** | 99 | Brightloop | ✓ | ✓ | ✓ | ✓ | ✓ | A 99: ICP fit (SaaS, 420 emp, US); Meta + Google ads live; hiring 2 marketing roles; Series B 6mo ago; VP Marketing on file |
| 2 | **A** | 93 | Cartwheel Market | ✓ | ✓ | ✓ | ✓ | ✓ | A 93: ICP fit (marketplaces, 880 emp, GB); Meta + Google ads live; hiring 1 marketing role; Series C 9mo ago; Chief Marketing Officer on file |
| 3 | **A** | 91 | Fernway Commerce | ✓ | ✓ | ✓ | ✓ | ✓ | A 91: ICP fit (e-commerce, 640 emp, NL); Meta + Google ads live; hiring 1 marketing role; Series A 8mo ago; Vice President, Growth on file |
| 4 | **A** | 88 | Lumen Apps | ✓ | ✓ | ✓ | ✓ | ✓ | A 88: ICP fit (apps, 150 emp, DE); Meta ads live; hiring 3 marketing roles; Seed 3mo ago; Head of Growth on file |
| 5 | **A** | 83 | Quillstack | ✓ | ✓ | ✓ | `·` | ✓ | A 83: ICP fit (SaaS, 1900 emp, IE); Meta + Google ads live; hiring 2 marketing roles; Head of Marketing on file |
| 6 | **A** | 76 | Parcelnest | ✓ | ✓ | `·` | ✓ | ✓ | A 76: ICP fit (e-commerce, 1200 emp, AU); Meta + Google ads live; Series B 14mo ago; Head of Performance on file |
| 7 | **A** | 75 | Leadharbor | ✓ | ✓ | ✓ | `·` | ✓ | A 75: ICP fit (lead gen, 260 emp, US); Google ads live; hiring 2 marketing roles; CMO on file |
| 8 | **B** | 88 | Orbitcart | `·` | ✓ | ✓ | ✓ | ✓ | B 88: outside ICP on 90 emp; Meta + Google ads live; hiring 2 marketing roles; Seed 5mo ago; CMO on file · capped at B: partial ICP |
| 9 | **B** | 79 | Tidepool Health | `·` | ✓ | ✓ | ✓ | ✓ | B 79: outside ICP on Healthtech; Meta + Google ads live; hiring 1 marketing role; Series A 9mo ago; VP of Marketing on file · capped at B: partial ICP |
| 10 | **B** | 73 | Velvetbox | `·` | ✓ | ✓ | `·` | ✓ | B 73: outside ICP on 2400 emp; Meta + Google ads live; hiring 2 marketing roles; Chief Marketing Officer on file |
| 11 | **B** | 69 | Gridline | `·` | ✓ | ✓ | `·` | ✓ | B 69: outside ICP on CA; Meta + Google ads live; hiring 1 marketing role; Head of Performance Marketing on file |
| 12 | **B** | 66 | Snapquote | ✓ | ✓ | ✓ | `·` | ✓ | B 66: ICP fit (apps, 130 emp, AU); Meta ads live (Google check failed); hiring 1 marketing role; VP Growth on file |
| 13 | **B** | 59 | Hopscale | ✓ | ✓ | `·` | `·` | ✓ | B 59: ICP fit (SaaS, 300 emp, US); Meta ads live; VP Marketing on file |
| 14 | **B** | 55 | Driftwood Stays | ✓ | ✓ | `·` | `·` | `·` | B 55: ICP fit (marketplaces, 340 emp, ES); Meta + Google ads live |
| 15 | **B** | 55 | Nimbletrail | ✓ | `·` | ✓ | `·` | ✓ | B 55: ICP fit (marketplaces, 520 emp, FR); hiring 1 marketing role; Head of Growth on file |
| 16 | **B** | 55 | Pinecrest Leads | ✓ | ✓ | `·` | `·` | `·` | B 55: ICP fit (lead gen, 180 emp, GB); Meta + Google ads live |
| 17 | **C** | 49 | Kitewell | `·` | ✓ | `·` | `·` | `·` | C 49: outside ICP on BR; Meta + Google ads live |
| 18 | **C** | 45 | Sundial Software | `·` | `·` | ✓ | `·` | ✓ | C 45: outside ICP on JP; hiring 1 marketing role; VP Marketing on file |
| 19 | **C** | 45 | Tallgrass Apps | ✓ | ✓ | `·` | `·` | `·` | C 45: ICP fit (apps, 600 emp, US); Meta ads live |
| 20 | **C** | 43 | Bluefinch Market | ✓ | `·` | `·` | `·` | ✓ | C 43: ICP fit (marketplaces, 210 emp, GB); Head of Growth on file |
| 21 | **C** | 42 | Mapleworks | `·` | ✓ | `·` | - | ✓ | C 42: outside ICP on 45 emp, CA; Meta ads live (Google not checked); CMO on file · not checked: funding |
| 22 | **C** | 41 | Stonebridge Logistics | `·` | ✓ | ✓ | - | ✓ | C 41: outside ICP on 3000 emp, Logistics; Meta ads live (Google not checked); hiring 1 marketing role; Head of Marketing on file · not checked: funding |
| 23 | **C** | 33 | Ember & Oak Goods | `·` | ✓ | `·` | `·` | `·` | C 33: outside ICP on 95 emp; Meta ads live |
| 24 | **C** | 30 | Quietharbor | ✓ | `·` | `·` | `·` | `·` | C 30: ICP fit (apps, 400 emp, US) |
| 25 | **C** | 21 | Copperleaf Legal | `·` | ✓ | `·` | - | `·` | C 21: outside ICP on 60 emp, Legal Services; Meta ads live (Google not checked) · not checked: funding |

Rows worth a look:

- **Leadharbor (A 75)** sits exactly on the tier A line.
- **Orbitcart (B 88)** scores like an A but has 90 employees, so the partial-ICP
  rule caps it at B.
- **Snapquote**: the Google source failed permanently. The reason says so, and
  the score is still produced.
- **Driftwood Stays**: Google timed out once and the retry succeeded (see `.demo/run.jsonl`).
- **Pinecrest Leads** only lists "Assistant to the CMO" and a coordinator, so no
  decision maker is credited.
- **Copperleaf Legal**: below the ICP gate, so no money is spent on its paid lookups.

## Design decisions

**The agent orchestrates; code scores.** Claude decides which tools to call and
in what order. Every tool call stores its `SignalResult` on the server side.
`scoring.py` computes the score, tier and reason from those stored results, so
the model never writes a number or the reason text. After each agent session,
any signal the agent skipped is run directly and logged as a deviation.

**The reason is deterministic.** Each signal evaluator builds a short phrase
from source data ("Series B 6mo ago", "hiring 2 marketing roles"). The reason
joins the phrases of the signals that fired, plus any ICP misses, the tier cap
and signals that could not be checked. Same inputs, same reason, byte for byte.

**Mock mode uses the same code path.** Only the adapters differ. The scoring,
cost guard, approval store, checkpointing and CRM diffing are what run in
production.

**Missing data counts as zero by default.** Using zero instead of rescaling
the other weights is conservative: a company does not reach tier A because a
source was down. Switch with `missing_signal_policy: renormalize`.

**Paid lookups only for plausible accounts.** The free ICP pre-pass runs first.
Companies below `min_strength_for_paid_checks` never reach a paid source.

**Safe defaults everywhere.** Dry run is on, an unanswered approval means "do
not spend", the daily budget is a hard ceiling, and a source that breaks
degrades one signal instead of stopping the run. In real mode without Telegram
configured, nobody can approve, so paid batches over the threshold are refused.
The auto-approving mock approver is never used in real mode unless you ask for
it with `--approval mock`.

**The SDK is an optional extra.** `claude-agent-sdk` bundles the Claude Code
CLI (about 300 MB), so it lives in `pip install -e '.[agent]'`. Without it, or
without `ANTHROPIC_API_KEY`, the deterministic agent calls the same tools in a
fixed order and produces identical scores.

## What's mocked vs real

| Component | Mock (`--mode mock`, default) | Real (`--mode real`) | Status |
|---|---|---|---|
| Meta Ad Library | `data/mock_sources.json` | Graph API `/ads_archive` with token, paging, throttle-code handling | Implemented. The API only covers non-political ads delivered in the EU/UK |
| Google Ads Transparency | fixture | SerpApi `google_ads_transparency_center` engine, rate-limited | Implemented; response fields marked TODO to verify against your plan |
| Hiring | fixture | Greenhouse, Lever, Ashby public job-board APIs | Implemented, no key needed |
| Funding | fixture | Crunchbase API v4 organization lookup | Implemented; field access depends on your plan (TODO noted) |
| HubSpot | local JSON file standing in for the CRM | CRM v3 batch read/update, 429 + `Retry-After`, property bootstrap | Implemented |
| Telegram approval | `MockApprover` (approve / reject / timeout) | Bot API: inline buttons, long polling, approver allow-list | Implemented |
| Agent loop | deterministic orchestrator | Claude Agent SDK, in-process MCP tools, no built-in tools | Implemented |
| Cost guard, checkpoints, scoring, logging | same code in both modes | same | Implemented |

A real source with a missing credential reports "unavailable" for its signal
and logs which variable to set. It does not crash the run.

## Cost model

Per run, paid spend is:

```
companies passing the ICP gate × (google_ads + funding per-lookup cost)
```

With the default assumptions in `scoring.yaml` ($0.015 per Google lookup,
$0.08 per funding lookup). The prices are assumptions: set them to your
contracts.

| Companies per run | Pass ICP gate (≈70%) | Paid lookups | Est. data cost | Needs approval at $1.00? |
|---:|---:|---:|---:|:---:|
| 25 (demo) | 22 | 44 | $2.09 | yes |
| 200 | 140 | 280 | $13.30 | yes (also over the $10 daily budget: refused) |
| 1,000 | 700 | 1,400 | $66.50 | yes, and raise the daily budget |

Other costs:

- **Claude model usage.** Each company is one short session (about six tool
  calls). The SDK reports `total_cost_usd` per session, which is logged.
  `CLAUDE_MAX_BUDGET_USD_PER_COMPANY` hard-caps each session.
- **Free sources.** Meta Ad Library, careers boards and HubSpot API calls cost
  nothing per call; they are rate-limited instead.
- **Hosting.** One small VPS. The run is I/O-bound and uses SQLite.

## Configuration

Everything that affects a score is in [`config/scoring.yaml`](config/scoring.yaml):
weights, tier cut-offs, ICP definition, industry aliases, country groups, hiring
keywords, funding window, title ladder and exclusion patterns, and costs. Every
score stores a hash of this config. Secrets and runtime flags are documented in
[`config/.env.example`](config/.env.example).

## Running for real

```bash
cp config/.env.example config/.env     # add keys
make install-agent                     # optional: the Claude Agent SDK
.venv/bin/lead-scoring ensure-hubspot-properties
.venv/bin/lead-scoring score --mode real --input your_list.json            # dry run
.venv/bin/lead-scoring score --mode real --input your_list.json --no-dry-run
```

On a VPS: `sudo ./deploy/install.sh` installs a systemd timer (or `--cron`). See
[RUNBOOK.md](RUNBOOK.md).

## Repo layout

```
config/            scoring.yaml (rules), .env.example (every env var)
src/lead_scoring/
  agent.py         tools, Claude Agent SDK loop, deterministic agent
  scoring.py       score math, tiers, reason string
  signals.py       signal evaluators + runner (retries, cost tracking, gates)
  titles.py        seniority ladder matching
  cost_guard.py    estimate → threshold → approval → safe default
  approval/        Telegram approval (inline buttons, persisted, resumable)
  adapters/        meta_ads, google_ads, hiring, funding, hubspot (Mock + Real)
  checkpoint.py    SQLite: runs, results, approvals, spend, CRM ledger
  runner.py        the pipeline
  cli.py           lead-scoring command
data/              25 fake companies, mock source data, committed sample output
deploy/            crontab, systemd service + timer, install.sh
tests/             131 offline tests
```

All companies, people and domains are invented (`.example` domains). No real
company data is included.

## License

MIT
