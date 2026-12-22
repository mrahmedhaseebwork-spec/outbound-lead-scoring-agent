# Architecture

## Data flow

```
company list ──► ICP pre-pass ──► cost guard ──► agent scoring ──► score + tier ──► CRM write-back ──► priority list
 (JSON)           (free)           (approve?)     (per company)     (scoring.py)     (HubSpot batch)     (CSV / MD)
                                       │                │                 │
                                       ▼                ▼                 ▼
                                   Telegram        adapters          SQLite checkpoint
```

### 1. List

`runner.load_companies` validates the input against the `Company` Pydantic
model and rejects duplicate ids. Each company carries optional per-source ids:
`hubspot_id`, `careers_board` (`greenhouse:token`, `lever:company`,
`ashby:org`), `meta_page_id` and `crunchbase_permalink`.

The input file's hash and the config hash identify a run. A resumed run must
match both. Otherwise half the results would come from different rules.

### 2. ICP pre-pass (free)

`evaluate_icp` scores employees, industry (with aliases) and country (with
groups such as `EU`) as a weighted strength between 0 and 1. Companies below
`icp.min_strength_for_paid_checks` are marked as not worth paid lookups. This
stage spends nothing and decides the size of the paid batch.

### 3. Cost guard

`CostGuard.estimate` prices every paid lookup for the gated companies from
`costs.per_lookup_usd`. `authorize` then decides, in order:

| Condition | Result |
|---|---|
| Estimate is $0 | run |
| Today's spend + estimate > `daily_budget_usd` | refuse (no override) |
| Estimate ≤ `approval_threshold_usd` | run |
| Otherwise | ask on Telegram and block |

Telegram answers: **approve** runs the paid lookups. **Reject**, **timeout**,
or Telegram being unreachable until the deadline all mean "do not spend". The
run always continues. Paid signals are just marked `skipped`.

The request key is `<run_id>:paid-batch`. A resumed run finds the stored
decision and does not ask twice.

### 4. Agent scoring

`ScoringTools` exposes five tools: `check_icp_fit`, `check_paid_media`,
`check_hiring`, `check_funding` and `check_contacts`. Each tool:

- calls `SignalRunner`, which fetches data through an adapter with retries and
  backoff, records paid spend, and applies the ICP and approval gates;
- stores the resulting `SignalResult` against the company;
- returns only facts to the model (status, strength, a short detail), never a score;
- is idempotent: a repeat call returns the stored result and never pays twice.

`ClaudeScoringAgent` runs one Claude Agent SDK session per company, with an
in-process MCP server holding only these tools (`tools=[]` turns off the
built-in shell and file tools). `DeterministicAgent` calls the same tools in a
fixed order. After either agent finishes, `ScoringTools.complete` runs any
signal the agent missed, so every company has all five results.

### 5. Score and tier

`scoring.score_company`:

```
score = round_half_up(100 × Σ weightᵢ × strengthᵢ / Σ weightᵢ)
tier  = A if score ≥ tiers.A (and full ICP, if tier_a_requires_full_icp)
        B if score ≥ tiers.B
        C otherwise
reason = "<tier> <score>: " + details of fired signals
         [+ " · capped at B: partial ICP"] [+ " · not checked: <signals>"]
```

The `Score` is written to the SQLite checkpoint immediately, before the next
company starts.

### 6. CRM write-back

`HubSpotSync.push` works on all scores in the run, including ones from before a
resume:

1. Skip companies without a `hubspot_id`.
2. Batch-read current `lead_tier`, `lead_score` and `lead_score_reason`.
3. Skip companies whose tier, score and reason are unchanged (`lead_scored_at`
   alone never triggers a write).
4. Write the payload to `out/hubspot_payload.json`.
5. In dry run (the default), stop there. Otherwise batch-update in chunks of
   100 through a token-bucket limiter, retrying 429s using `Retry-After`.
6. Record each pushed fingerprint in the `crm_ledger` table. If step 2 fails,
   the ledger decides what is unchanged instead.

### 7. Priority list

Sorted by tier, then score, then name. Written to `out/priority_list.csv` and
`out/priority_list.md`, and printed as a table.

## State

One SQLite file (`state/state.db`, WAL mode):

| Table | Purpose |
|---|---|
| `runs` | run id, input hash, config hash, status |
| `results` | one `Score` JSON per company per run (the checkpoint) |
| `approvals` | approval requests, Telegram message id, decision, who decided |
| `spend` | every paid lookup, for the daily budget |
| `crm_ledger` | last fingerprint pushed per company |
| `kv` | Telegram `getUpdates` offset |

## Failure modes and recovery

| Failure | Detection | Behaviour | Recovery |
|---|---|---|---|
| Process crash / VPS reboot mid-run | run row stays `running` | scored companies are already in `results` | Run the same command again. It resumes with the same run id and scores only what is left. |
| Source timeout, 429, 5xx | `TransientSourceError` | jittered exponential backoff, honours `Retry-After` | Automatic. After the final attempt the signal is `unavailable`. |
| Source down or bad credentials | `PermanentSourceError` | that signal is `unavailable` for affected companies; the reason says "not checked" | Fix the key or source, then run with `--fresh` to rescore. |
| Missing credential in real mode | logged at startup | source reports `unavailable` | Set the variable named in the log. |
| HubSpot rate limit | 429 | limiter + retries with `Retry-After` | Automatic. Failed batches are counted and logged, the rest continue. Re-run to push them: unchanged records are skipped. |
| HubSpot read fails | `SourceError` on batch read | falls back to the local ledger for idempotency | Automatic. |
| Telegram unreachable | network errors while polling | keeps retrying with backoff until the deadline, then `timeout` = do not spend | Automatic. The decision is stored; next run asks again. |
| Nobody answers approval | deadline passes | `timeout` = do not spend; message updated | Answer faster or raise `approval_timeout_seconds`. |
| Restart while waiting for approval | pending row with a message id | same message, same deadline, no duplicate sent | Automatic. |
| Real mode, Telegram not configured | no bot token / chat id | paid batches over the threshold are refused (`NoApprovalChannel`) | Configure Telegram, or keep batches under the threshold. |
| Daily budget reached | spend table | paid batch refused without asking | Wait for the next UTC day or raise `daily_budget_usd`. |
| Claude session error | `ClaudeSDKError` / `OSError` | logged; remaining signals run directly | Automatic. Scores are unaffected. |
| Agent skips a tool | `ScoringTools.missing` | the tool is run directly, deviation logged | Automatic. |
| Bad config | Pydantic validation | run refuses to start, exit code 2 | Fix `scoring.yaml`. |
| Config or input changes mid-run | different hash | new run instead of resuming | By design. |
