# Runbook

Paths assume the VPS install from `deploy/install.sh` (`/opt/lead-scoring`,
user `leadscoring`). Logs are JSON lines in `logs/lead-scoring.jsonl`.

Useful commands:

```bash
cd /opt/lead-scoring
sudo -u leadscoring .venv/bin/lead-scoring status          # recent runs and approvals
systemctl list-timers lead-scoring.timer                   # next scheduled run
journalctl -u lead-scoring.service --since today           # service output
jq -c 'select(.level=="WARNING" or .level=="ERROR")' logs/lead-scoring.jsonl | tail -50
```

## Daily checks (2 minutes)

1. **Did it run?** `lead-scoring status`: today's run should be `completed`. A
   run stuck in `running` means it crashed or is waiting for approval.
2. **Any errors?** Filter the log for `ERROR`. Expect none.
3. **Degraded sources?** Count "unavailable" warnings per source:
   ```bash
   jq -r 'select(.msg|test("unavailable")) | .msg' logs/lead-scoring.jsonl | sort | uniq -c
   ```
   One or two is normal. A whole batch means a source is down (see below).
4. **Spend.** Check today's approval in `status` and the `run finished` log line
   (`spent_usd`).
5. **CRM.** The `run finished` line shows `crm_updated`. After the first full
   run, most days should update only companies whose signals changed.

## Weekly checks

- Review the tier mix in `out/priority_list.md`. A sudden shift (e.g. tier A
  doubling) usually means a config change or a source returning bad data.
- Check that A-tier reasons look right for 5 random companies.
- Prune old logs (the crontab does this; check it ran).
- Review `TELEGRAM_APPROVER_IDS` still matches the people allowed to approve spend.
- Check API key expiry dates (Meta tokens expire; long-lived tokens last about 60 days).
- `pip list --outdated` in the venv; update in a branch, run `make test`.

## HubSpot is rate-limiting

**Symptoms:** `transient failure, retrying` warnings with `label: hubspot ...`;
`CRM batch failed` errors; `crm_updated` lower than `to_update`.

1. Retries with `Retry-After` happen automatically. Occasional 429s need no action.
2. If batches fail after retries, lower `HUBSPOT_RATE_PER_SEC` in `config/.env`
   (default 8/s; the limit is shared with other integrations on the same portal).
3. Check for other apps on the portal using the same private app quota.
4. Re-run the push. Only changed records are written, so re-running is safe:
   ```bash
   sudo -u leadscoring .venv/bin/lead-scoring score --mode real --no-dry-run
   ```
   (A completed run starts fresh; companies whose scores have not changed are
   skipped at the CRM step.)
5. A `401`/`403` is a token or scope problem, not a rate limit: the private app
   needs `crm.objects.companies.read`, `crm.objects.companies.write` and
   `crm.schemas.companies.write`.

## A signal source breaks

**Symptoms:** many `<source> unavailable` warnings; reasons ending in
`not checked: paid media` or `not checked: funding`; tier mix drops.

1. Find the error: `jq 'select(.msg|test("unavailable"))' logs/... | head`.
2. **Timeouts or 5xx:** the provider is down. Runs keep going and score the
   signal as zero. Wait it out.
3. **401/403:** the key expired or was revoked. Rotate it in `config/.env`.
4. **Meta error codes 4, 17, 613:** throttling. These are retried with backoff
   (up to 30 s per wait). If persistent, run less often or split the list.
5. **Parsing errors after a provider change:** the response shape changed.
   Fix the adapter in `src/lead_scoring/adapters/`, add a test, deploy.
6. After the fix, rescore affected companies: `lead-scoring score --mode real --fresh`.
7. If a source will be down for days and you do not want scores to drop, set
   `missing_signal_policy: renormalize` temporarily. Note this in the change log,
   because scores will not be comparable with other days.

## Telegram is unreachable

**Symptoms:** `Telegram unreachable, will retry until deadline` warnings; runs
show `Spend NOT APPROVED: approval timed out`.

1. The safe default already applied: no money was spent and the run finished
   with paid signals skipped. Nothing is broken.
2. Check the bot: `curl -s https://api.telegram.org/bot$TELEGRAM_BOT_TOKEN/getMe`.
3. `409 Conflict` on `getUpdates` means a webhook is set on this bot. Remove it:
   `curl -s https://api.telegram.org/bot$TELEGRAM_BOT_TOKEN/deleteWebhook`.
4. Check the VPS can reach `api.telegram.org` (firewall, DNS).
5. To run paid lookups today without Telegram, run by hand within the threshold
   (a smaller `--input`), or temporarily raise `approval_threshold_usd` and put
   it back afterwards. Both are recorded in the logs.

## An approval is pending and the run is waiting

The run blocks for up to `approval_timeout_seconds` (default 15 minutes).

- Answer in Telegram. The run continues within one poll interval (about 25 s).
- If the process was killed while waiting, re-run the same command: it reuses
  the same message and deadline.
- Clicks from users not in `TELEGRAM_APPROVER_IDS` are ignored and logged.

## A run crashed

1. `lead-scoring status` shows it as `running` with a partial `scored` count.
2. Fix the cause (see the log), then re-run the same command with the same input
   file. It resumes. Do not use `--fresh` unless you want to rescore everything.
3. If `scoring.yaml` or the input file changed in between, a new run starts.
   This is deliberate.

## Daily budget refused the batch

Log line: `paid batch refused ... daily budget`. Either wait for the next UTC
day, or raise `costs.daily_budget_usd` in `scoring.yaml` after checking why
spend is higher than expected (larger list? a repeated run?).

## Changing scoring rules

1. Edit `config/scoring.yaml` in a branch.
2. Run `make test` and `make demo` and compare the tier mix with
   `data/sample_output.md`. If the change is intended, run `make sample` and
   commit the new sample.
3. Deploy. The next run gets a new config hash, so scores from different rules
   are never mixed in one run. Changed scores are written to HubSpot; unchanged
   ones are skipped.

## Rotating secrets

Edit `config/.env` (mode 600, owned by `leadscoring`). No restart is needed:
each run reads it fresh. Never commit it; `.gitignore` excludes it.
