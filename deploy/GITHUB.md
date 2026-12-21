# Private GitHub-hosted five-week Alpaca paper trial

This is an alternative to systemd. Do not run both schedulers for the same scored account.
The checked-in config remains **dry-run and unarmed**. This implementation does not push source,
create a real state branch, set secrets, deliver alerts, or activate a trial during local testing.
Review and publish these changes to your **private repository's default branch** yourself first.

## Scheduling and Free-plan budget

`.github/workflows/paper-trial.yml` uses standard `ubuntu-24.04`, Python 3.12, a six-minute job
limit and one shared, non-canceling concurrency group, `alpaca-paper-state-v1`. All manual modes use
that group too. There are no push, pull-request, or state-branch push triggers.

| New York time | Purpose |
|---|---|
| Weekdays 09:45 | Primary decision/submission |
| Weekdays 10:05, 10:25, 10:40 | Recovery backups within the existing window |
| Weekdays 10:55 | Reconcile and detect missed/incomplete sessions; never submit |
| Daily 16:25 | Historical closing marks, reconciliation and final reporting |

Native `timezone: America/New_York` follows DST. Holidays, early closes and the exact previous
completed session are still enforced by Python. The 16:25 run also retrieves an early close's
historical 13:00 mark. The actual execution clock always wins: a delayed job after 10:45 cannot
submit, regardless of its trigger timestamp. GitHub may delay/drop scheduled jobs; this cannot
provide an exact-start SLA. An independent monitor detects absence, including quota exhaustion.
Sources: [schedule syntax](https://docs.github.com/en/actions/reference/workflows-and-actions/workflow-syntax#onschedule),
[scheduled-run delays](https://docs.github.com/en/actions/how-tos/troubleshoot-workflows).

There are at most **160 scheduled jobs / 960 runner minutes across 35 days**, even if each reaches
its six-minute limit. A 31-day month with 23 weekdays has at most 146 jobs / 876 minutes. Manual
runs, reruns and your other repositories consume the same owner allowance. This workflow uploads
no Actions artifacts and creates no releases/Pages site. One pip cache key per requirements/Python
version uses the normal included cache allowance; do not enable extra cache storage.

Current GitHub Free documentation specifies **$12/month included compute**, equivalent to 2,000
standard 2-core Linux minutes at $0.006/minute; older dashboards/docs may show the minute allowance.
It also includes 500 MB artifact storage and 10 GB cache storage. Other eligible account compute
can draw from the same pool. Reserve at least 1,100 standard Linux minutes ($6.60) for this trial
and manual verification, and inspect actual usage after the first jobs. These are maximum-job-time
estimates, not a guarantee about dependency download speed or other account use.
Sources: [included usage](https://docs.github.com/en/billing/reference/product-usage-included),
[Actions billing](https://docs.github.com/en/billing/concepts/product-billing/github-actions),
[runner rates](https://docs.github.com/en/billing/reference/actions-runner-pricing).

## 1. Repository and billing setup — operator actions

1. Confirm **Settings → General → Danger Zone → repository visibility: Private**. Keep it private
   for the entire trial and archive. Every restore/checkpoint also verifies privacy through GitHub's API.
2. Merge/publish the reviewed code and workflow onto the default branch. Do not commit credentials,
   private local databases, or run reports to the source branch. Keep the checked-in config unchanged.
3. **Settings → Actions → General**: allow the two pinned official actions (`actions/checkout` and
   `actions/setup-python`); permit workflow contents writes. The workflow requests only `contents: write`.
   It uses the short-lived automatic `GITHUB_TOKEN`; no PAT or deploy key is required. It will not run
   from a non-default branch or a public repository.
4. In the **repository owner's** billing settings, open **Billing & licensing → Budgets and alerts**.
   Configure a $0 paid-overage Actions budget, with **Stop usage when budget limit is reached** enabled,
   and enable 90%/100% included-usage notifications. Do not use an alert-only budget. Keep paid extra
   cache storage disabled. An account without a valid payment method is blocked after included compute
   is exhausted; this is the simplest strict no-charge setup. If a shared billing policy prevents a
   zero-overage stop, resolve that before activation. Budgets do not retroactively cap prior charges.
   [Budget setup](https://docs.github.com/en/billing/how-tos/set-up-budgets),
   [no-payment-method behavior](https://docs.github.com/en/billing/concepts/product-billing/github-actions).
5. Ensure existing owner usage leaves the reserved allowance above. Running out of quota stops
   execution; Healthchecks must then alert. Do not enable larger runners or a paid runner image.

Optional GitHub CLI commands below run from your local authenticated checkout. They are setup
instructions, not commands this implementation has executed against your repository:

```bash
gh auth login
# OWNER/REPO is your private GitHub repository, not a broker identifier.
export GH_REPO=OWNER/REPO
gh repo view --json visibility --jq .visibility
gh variable set PAPER_TRIAL_ARMED --body false
read -r -p 'Trial start date (YYYY-MM-DD, New York): ' TRIAL_START
gh variable set PAPER_TRIAL_START --body "$TRIAL_START"
```

Choose a start after the smoke test and monitor verification. It is persisted in the state manifest;
changing it after initialization is refused. Cutoff remains New York midnight 35 calendar days later.
Do not initialize a second scored trial by deleting/resetting state.

## 2. Secrets — enter privately in GitHub

Use **Settings → Secrets and variables → Actions → New repository secret**, or `gh secret set NAME`
(the CLI prompts for the value). Do not put values in shell command arguments or paste them into chat.

| Secret | Meaning |
|---|---|
| `ALPACA_API_KEY` | Scored paper account API key |
| `ALPACA_SECRET_KEY` | Scored paper account secret |
| `ALPACA_ACCOUNT_ID` | Intended scored paper account binding |
| `VERIFY_ALPACA_API_KEY` | Separate verification paper account API key |
| `VERIFY_ALPACA_SECRET_KEY` | Separate verification paper account secret |
| `VERIFY_ALPACA_ACCOUNT_ID` | Separate verification account binding |
| `HEALTHCHECKS_PING_URL` | Secret UUID-form ping URL from the independent monitor |

```bash
gh secret set ALPACA_API_KEY
gh secret set ALPACA_SECRET_KEY
gh secret set ALPACA_ACCOUNT_ID
gh secret set VERIFY_ALPACA_API_KEY
gh secret set VERIFY_ALPACA_SECRET_KEY
gh secret set VERIFY_ALPACA_ACCOUNT_ID
```

Confirm both account bindings against their private Alpaca dashboards. The verification account
must differ from the scored account. The adapter maps the scored binding into the verification
utility's separation check; no account identifiers enter config, output, heartbeat, or reports.
Do not add any optional endpoint override: the existing paper-only endpoint guards remain in force.
Use a dedicated scored account with no other automation, outside-universe holdings, or manual flows.

## 3. Independent free monitor — operator signup and delivery test

Create a **Healthchecks.io Hobbyist** account/check. The free plan monitors 20 jobs; no credit card
is required. Enable its free email integration and verify the recipient. Use these check settings:

- Schedule type: **Cron**; expression **`45 9 * * 1-5`**.
- Time zone: **America/New_York**.
- Grace time: **90 minutes**. This gives primary/backups until 10:45 and alerts on complete silence
  by approximately 11:15 New York. Queueing/delivery latency may add delay.
- Ping URL: default HTTPS UUID form **`https://hc-ping.com/<uuid>`**, stored only as the secret below.
- Pause the check until the intended trial start after testing; resume before the first 09:45 run.

```bash
gh secret set HEALTHCHECKS_PING_URL
gh workflow run paper-trial.yml -f mode=monitor-probe
# Confirm an actual failure notification arrives in your mailbox, then recover the check:
gh workflow run paper-trial.yml -f mode=monitor-recover
```

These two explicit manual actions send real monitor test signals when you run them. They never
access Alpaca or trial state. Do not immediately recover before confirming notification delivery.
Sources: [free plan](https://healthchecks.io/pricing/),
[cron/timezones](https://healthchecks.io/docs/cron/), [ping/failure API](https://healthchecks.io/docs/http_api/).

Success is derived from the existing heartbeat/session checker **after** the final state checkpoint
is acknowledged. Pending/retrying work before the deadline does not send success. Exhausted failures
send `/fail`; missing runners, failed dependency installation, quota exhaustion or a disabled workflow
produce no completion ping and are detected by Healthchecks independently of GitHub. Only sanitized
status/date/durability are sent; broker data, account identifiers and P&L stay in the private repo.
Holidays are normal successful checks. A fresh but missed/incomplete session is not healthy. Configure
GitHub Actions failure emails as a secondary channel. No independent service is created or contacted
by the offline tests.

## 4. Initialize the private state branch once

Keep `PAPER_TRIAL_ARMED=false`. After `PAPER_TRIAL_START` is set:

```bash
gh workflow run paper-trial.yml -f mode=initialize
gh run list --workflow paper-trial.yml --limit 5
```

Wait for successful completion. In the repository branch selector, inspect **`paper-state`**. It is an
orphan state-only branch containing `manifest.json`, `trial.sqlite` and `verification.sqlite`; it does
not contain a second source tree. Initialization refuses an existing branch. Normal ticks refuse a
missing/corrupt branch or changed start date, and never initialize an empty replacement automatically.
If branch policies block `GITHUB_TOKEN` pushes, fix the policy while unarmed; do not add force pushes,
merge/rebase state snapshots, or bypass the gate. Where your plan supports it, disallow deletion and
force updates of the state branch while permitting workflow fast-forward updates. Restrict repository
write access. Never rewrite/roll back this branch; a stale restore can hide broker-accepted orders.

Each runner uses an isolated temporary clone and SQLite's backup API. Before **every** order POST it
commits and pushes the baseline, full order plan, stable client IDs and that leg's `submitting` marker,
then verifies the remote branch tip. A rejected push, unavailable privacy check, stale writer, lost
acknowledgement or timeout fails closed before the POST. It never uses a cache/artifact as authoritative
state. After accepted orders, a final checkpoint records observations, heartbeat and report. If the
runner disappears first, the next runner restores `submitting` and queries the broker by client ID.
A 404 after an attempted intent remains ambiguous and halts the session; the adapter cannot infer
non-acceptance from missing local files. Even a checkpoint acknowledgement lost before any POST can
therefore require manual review. This conservative stop is intentional.

## 5. Isolated paper smoke test — explicit broker authorization

During 09:45–10:45 New York on an open regular session, with the trial still unarmed:

```bash
gh workflow run paper-trial.yml -f mode=smoke
gh run list --workflow paper-trial.yml --limit 5
```

This explicitly authorizes **one $10 buy of the first baseline-universe symbol on the distinct
verification paper account**. Repeat `mode=smoke` if still pending; accepted/filled/rejected legs
are not replayed. `mode=smoke-reconcile` performs only broker reads and state checkpoints:

```bash
gh workflow run paper-trial.yml -f mode=smoke-reconcile
```

Require `Isolated paper verification: filled` and successful workflow completion. That confirms
account binding, open-order lookup, persisted client-ID lookup, submission and subsequent quantity/
average-price reconciliation. Its database and positions are separate from scoring. The $10 position
remains in the verification account. A pending result can make the workflow nonzero until the next
reconciliation; inspect its status, not just the first job badge. Never delete verification state to
retry an unknown outcome. In `paper-state`, confirm the scored `trial.sqlite` has no scored baseline
or order plan yet. Raw database contents should be inspected/downloaded privately, not printed in logs.

## 6. Activate

Before the first eligible session, confirm private visibility, reserved Free allowance, zero-overage
billing control, initialized state, successful smoke test, tested monitor email and start date.
Disable any systemd/other scheduler targeting the scored account. Resume the Healthchecks check.
Then explicitly arm only the GitHub adapter:

```bash
gh variable set PAPER_TRIAL_ARMED --body true
# Optional immediate tick; it still obeys start/session/window/cutoff:
gh workflow run paper-trial.yml -f mode=tick
gh run list --workflow paper-trial.yml --limit 5
```

The checked-in `config.yaml` stays dry-run/unarmed. GitHub's adapter projects the runtime config from
that baseline plus the explicit variable/start, and supplies only environment secrets. Orders are
eligible only after account authentication. Monitor the first session's `paper-state` commits and
heartbeat privately: one session claim, persisted baseline/plan, broker-reported executions, and a
successful Healthchecks completion. Do not cancel a workflow near submission; queued backups handle
recovery. Concurrency prevents overlapping modes, but GitHub can replace a pending run with a newer
one; correctness depends on durable state, not queue order.

The trial stops submitting at its five-week cutoff. Keep schedules active afterward for outstanding
order reconciliation, closing-equity recovery and report generation. A delayed/manual tick after
cutoff can never start a new order. After reviewing the final report and all outstanding outcomes:

```bash
gh variable set PAPER_TRIAL_ARMED --body false
```

Also pause the Healthchecks check after the trial is archived; otherwise it correctly alerts when
pings stop. Unarming does not cancel already accepted broker orders. If emergency unarming happens
mid-trial, reconcile privately with the broker and preserve state before any reactivation.

## 7. Retrieve the final report privately

The report is committed automatically to:

```
paper-state:paper-trial-artifacts/final-report.md
```

Open that branch/path in the private GitHub UI. Or retrieve it to a local private file without
printing its contents in Actions logs (run this yourself, outside Actions):

```bash
mkdir -p data/reports
set -o pipefail
gh api 'repos/{owner}/{repo}/contents/paper-trial-artifacts/final-report.md?ref=paper-state' \
  --jq .content | python -c 'import base64,sys;sys.stdout.buffer.write(base64.b64decode(sys.stdin.read()))' \
  > data/reports/final-paper-pnl.md
```

Report contents/missing-data behavior remain those of the tested trial engine: last eligible
session's historical closing equity, positions marked to market through account equity, external
cash flows, actual fill quantities/prices, and missed/unresolved sessions. No public release, Pages
site, public badge with private metadata, or emailed P&L is created. State/report Git history persists
privately beyond artifact retention; archive it securely, and do not make the repository public.

## Local verification and remaining deployment checks

```bash
conda run -n tradingbot python -B -m tests.run_offline
```

The GitHub tests use real temporary bare Git remotes plus fake Alpaca/HTTP clients. They erase a
runner's entire filesystem immediately after broker acceptance, restore only the remote checkpoint,
and assert the next runner reconciles without reposting the accepted order. They also cover failed
checkpoints, lost acknowledgements, stale writers, missing branches, delayed jobs, DST, monitor
health and private final-report publication. They never push this checkout or access real services.

Actual GitHub schedule delivery, Linux dependency installation, repository policies/token pushes,
private-repo billing settings, Alpaca behavior and Healthchecks email delivery remain operator
verification steps above. Six-minute limits bound compute use but can terminate slow jobs; the
pre-POST remote marker is what makes later reconciliation safe.
