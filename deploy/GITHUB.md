# Public source, private paper-trial runtime

The canonical repository is `zypher-4/trading-bot`. The checked-in configuration stays dry-run and
unarmed. Standard GitHub-hosted `ubuntu-24.04` runners reuse the Python trial engine; Neon Free holds
private runtime state and the final report. Do not run the systemd scheduler against the same account.

## Scheduling, permissions and cost

| America/New_York | Purpose |
|---|---|
| Weekdays 09:45 | Primary decision/submission |
| Weekdays 10:05, 10:25, 10:40 | Recovery within the submission window |
| Weekdays 10:55 | Reconcile and detect missed sessions; no new orders |
| Daily 16:25 | Closing valuation, reconciliation and final report |

Native timezone scheduling follows DST. Python checks holidays, early closes, the exact previous
completed session, and the actual clock immediately before submission. Delayed jobs after 10:45
cannot submit. GitHub schedules can be delayed or dropped; the independent monitor detects absence.
All modes share `alpaca-paper-state-v1` concurrency, with no cancellation of running jobs. Jobs have
a six-minute limit; broker work is bounded to 180 seconds. Recovery depends on durable checkpoints,
not trigger order or a final cleanup step.

Credentialed jobs require canonical `main` and schedule/manual events. Repository permissions are
`contents: read`; checkout does not retain credentials. There are no push/PR triggers, state branches,
artifact uploads or dependency caches. Broker exceptions and business output are suppressed; only
generic run statuses appear publicly. Anyone who can change canonical main can change credentialed
code: restrict write access and review changes before merging.

Standard hosted runners in public repositories are free. Do not enable larger runners, paid extra
storage or a paid Neon plan. This workflow uses no Actions artifact/cache storage. While private,
its maximum scheduled usage across 35 days is 160 jobs / 960 minutes, plus manual runs and other
account usage. Keep owner billing overage disabled / a stopping $0 budget where available, and inspect
usage after setup. Neon uses a dedicated Free project, fixed 0.25 CU and automatic suspension.
Snapshots are bounded to 1 MiB compressed, 64 versions per each of three streams. The latest SQLite
snapshot contains the complete ledger. Quota exhaustion fails closed before new submissions.

Sources: [GitHub billing](https://docs.github.com/en/billing/concepts/product-billing/github-actions),
[scheduling](https://docs.github.com/en/actions/reference/workflows-and-actions/workflow-syntax#onschedule),
[Neon Free limits](https://neon.com/docs/introduction/plans).

## 1. Keep unarmed; configure private storage

Run locally with authenticated GitHub CLI, never in an Actions log:

```bash
export GH_REPO=zypher-4/trading-bot
gh variable set PAPER_TRIAL_ARMED --body false
gh api repos/zypher-4/trading-bot/actions/variables/PAPER_TRIAL_ARMED --jq .value
```

Follow [Neon setup and recovery](NEON.md). The one-time owner helper creates restricted database
functions and a SQL-created `paper_runner` role, then stores only its connection as the Actions
secret `NEON_DATABASE_URL`. Owner credentials never enter GitHub. The role cannot modify snapshot
tables directly or create objects in the runtime schema. Connections require `verify-full` and a
bundled trusted CA certificate. Do not grant extra privileges or enable database public access
without authentication.

No `paper-state` branch should exist. Before exposing a previously private repository, inspect every
branch/tag/history blob and existing Actions logs/artifacts for private data. If any is found, stop
before changing visibility; simply deleting a current file does not remove historical exposure.

## 2. Secrets and synthetic storage verification

Enter values through Settings → Secrets and variables → Actions, or the interactive prompt
`gh secret set NAME`. Never put values in source, shell arguments or chat.

| Secret | Purpose |
|---|---|
| `NEON_DATABASE_URL` | Limited-role Neon connection; helper installs it |
| `ALPACA_API_KEY`, `ALPACA_SECRET_KEY`, `ALPACA_ACCOUNT_ID` | Scored paper credentials and binding |
| `VERIFY_ALPACA_API_KEY`, `VERIFY_ALPACA_SECRET_KEY`, `VERIFY_ALPACA_ACCOUNT_ID` | Distinct verification paper account |
| `HEALTHCHECKS_PING_URL` | Independent monitor's secret UUID-form ping URL |

Do not set endpoint overrides. Existing paper-only guards and the SMA strategy/universe remain
unchanged. Use a dedicated scored account without other automation or manual cash flows.

First test storage only, while unarmed; this step receives no Alpaca or heartbeat credentials:

```bash
gh workflow run paper-trial.yml --ref main -f mode=storage-test
gh run list --workflow paper-trial.yml --limit 5
```

Require workflow success and `Synthetic storage test passed.` This writes only the `storage-test`
stream: synthetic SQLite/report round-trip, fresh-runner restore, and stale-writer rejection. It
never initializes trial/verification streams or contacts Alpaca.

## 3. Independent free monitor

Create a Healthchecks.io Hobbyist check with free email delivery. Set Cron `45 9 * * 1-5`, timezone
`America/New_York`, grace 90 minutes. Keep the check paused until activation after delivery testing.
Store `https://hc-ping.com/<uuid>` as `HEALTHCHECKS_PING_URL`.

```bash
gh secret set HEALTHCHECKS_PING_URL
gh workflow run paper-trial.yml --ref main -f mode=monitor-probe
# Confirm the failure email arrives before recovering:
gh workflow run paper-trial.yml --ref main -f mode=monitor-recover
```

These explicit modes send real monitor signals. Success is sent only after acknowledged persistence
and completed heartbeat checks. Pending work before the deadline stays quiet. Exhausted failures send
`/fail`; a missing host/runner produces silence, which Healthchecks detects independently. Only
sanitized status, date and durability are sent, never orders or P&L. Holidays are healthy no-order
days. Enable GitHub failure emails as a secondary channel. Actual email delivery needs verification.
[Healthchecks free plan](https://healthchecks.io/pricing/), [cron settings](https://healthchecks.io/docs/cron/).

## 4. Initialize and verify a distinct paper account (later broker step)

### One-date verification: December 24, 2026

The workflow includes smoke-test triggers at **09:50, 10:10 and 10:30 America/New_York** on
December 24. They route only to the separate verification account, require
`PAPER_TRIAL_START=2026-12-28` and `PAPER_TRIAL_ARMED=false`, and use the existing Neon stream and
shared concurrency group. No scored-trial tick is enabled by these triggers. Python checks the
exact New York date/year before accessing storage or the broker. Cron has no year field, so the
entries can wake a job in a later year; its handler immediately reports skipped and does no test.
Remove the two one-date cron entries after verification when next updating the workflow.

There is **at most one $10 SPY paper order / one POST across all attempts**. The pre-submission
marker and stable client ID are confirmed in Neon first. Every subsequent attempt queries that
same ID; accepted, partially filled, rejected or ambiguous submissions are never posted again,
including confirmed transient rejections. The New York date and existing 10:45 deadline are checked
again after the checkpoint and immediately before POST. An unavailable checkpoint prevents POST.
The scored trial's strategy, universe, dry-run default and arming remain unchanged.

Check **Actions → Alpaca paper trial → Separate paper verification**. The public output contains
only `Paper verification: filled.`, pending/rejected/unresolved, or a generic failure status. Successful
verification requires a broker-reported positive fill quantity. Check exact fill quantity/average
price privately in the verification Alpaca dashboard's Orders/Activity; those details also persist
in the verification SQLite snapshot in Neon. No quantities, prices or identifiers appear publicly.
If the last attempt is still pending, a read-only broker reconciliation can be requested later:

```bash
gh workflow run paper-trial.yml --ref main -f mode=smoke-reconcile
```

That mode never submits orders. GitHub may delay or omit scheduled jobs; delayed runs after 10:45
cannot submit. Manual `smoke` submissions are constrained to December 24 too.

Choose the future trial start in New York, after verification. Set `PAPER_TRIAL_START=YYYY-MM-DD`
in repository variables. Changing it after initialization is refused. With arming still false:

```bash
gh variable set PAPER_TRIAL_START --body YYYY-MM-DD
gh workflow run paper-trial.yml --ref main -f mode=initialize
```

Initialization creates separate trial/verification streams and never resets existing state. The
trial has no equity baseline/order plan yet. During an open session at 09:45–10:45 New York:

```bash
gh workflow run paper-trial.yml --ref main -f mode=smoke
gh workflow run paper-trial.yml --ref main -f mode=smoke-reconcile
```

**The smoke command submits a $10 paper buy in the distinct verification account.** No manual
smoke dispatch is needed for the scheduled December 24 attempts. Successful reconciliation must confirm account binding,
open-order lookup, persisted client-ID lookup, submission, filled quantity and average price. A
pending result is nonzero until reconciliation confirms a fill. Accepted legs are never replayed.
Do not delete state to retry an unknown outcome. The verification holding remains in that account.

## 5. Activate and conclude (later activation step)

Require successful storage and paper verification, correct start date, tested monitor delivery,
Free-plan usage, and no competing scheduler. Resume Healthchecks before the first 09:45 run. Then:

```bash
gh variable set PAPER_TRIAL_ARMED --body true
gh workflow run paper-trial.yml --ref main -f mode=tick
```

The adapter authenticates the intended paper account and requires fresh account/risk/session data.
Before every POST, it commits the baseline, full plan, stable client IDs and `submitting` marker
atomically to Neon, rejects stale versions and verifies the result via a fresh read. Checkpoint
failure means no POST. After runner loss, the restored marker triggers client-ID lookup. Unknown
outcomes halt further submissions; even an acknowledgement lost before a POST may need private
manual review. Never roll back a stream, restore an old version as current, or reset it.

The cutoff is New York midnight 35 calendar days after start. Keep schedules and arming active after
cutoff for reconciliation and final closing valuation; Python refuses all new orders then. The
private final report uses the last eligible session's historical closing account equity, including
open positions, cash flows, fills and missed/unresolved sessions. Missing valuations are explicit.
After reviewing the report and resolving outstanding orders, set arming false and pause the monitor.
Unarming alone does not cancel accepted broker orders.

## 6. Retrieve the private report

In Neon's authenticated SQL Editor:

```sql
SELECT report_markdown FROM paper_runtime.final_reports WHERE stream='trial';
```

Or with `NEON_DATABASE_URL` entered privately into your local environment:

```bash
python -B -m tradingbot.neon_state report --output data/reports/final-paper-pnl.md
```

No row/report exists until the trial generates one. Do not run retrieval in public Actions logs.
Only generic statuses belong in GitHub; no report, snapshot, account binding or broker response
belongs in logs, summaries, caches, artifacts, branches or releases.

## Local verification

```bash
conda run -n tradingbot python -B -m tests.run_offline
```

The full suite uses fake brokers and temporary state with external network disabled. Real Postgres
integration tests start a temporary Unix-socket-only cluster when native Postgres binaries exist;
otherwise those tests explicitly skip. Tests cover failed checkpoints, unconfirmed commits, stale
writers, independent streams, and filesystem loss after simulated acceptance with no order replay.
Actual scheduling, Alpaca behavior and email delivery remain deployment checks.
