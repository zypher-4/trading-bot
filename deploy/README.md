# Five-week paper trial deployment

Nothing is activated by checking out this repository. Keep `config.yaml` dry-run enabled.
The SMA strategy and universe remain the baseline. Deploy the reviewed working tree including
its trial changes; HEAD alone does not identify this uncommitted implementation.

## Host and credential actions (operator required)

Use an always-on Linux host with Python 3.12 and systemd. Commands below run **on that host**,
from `/opt/tradingbot`, after copying the reviewed source there. Do not copy local run data.

```bash
sudo useradd --system --home /var/lib/tradingbot --shell /usr/sbin/nologin tradingbot
sudo install -d -o tradingbot -g tradingbot -m 0700 /var/lib/tradingbot
sudo install -d -o root -g tradingbot -m 0750 /etc/tradingbot
python3.12 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
read -r -p 'Trial start date (YYYY-MM-DD): ' TRIAL_START
PYTHONPATH=. .venv/bin/python deploy/prepare_config.py --start "$TRIAL_START" --output /tmp/tradingbot-trial.yaml
sudo install -o root -g tradingbot -m 0640 /tmp/tradingbot-trial.yaml /etc/tradingbot/trial.yaml
rm /tmp/tradingbot-trial.yaml
sudo install -o root -g tradingbot -m 0640 /dev/null /etc/tradingbot/trial.env
sudoedit /etc/tradingbot/trial.env
```

Enter `ALPACA_API_KEY`, `ALPACA_SECRET_KEY`, and `ALPACA_ACCOUNT_ID` privately in that file.
Optional `ALPACA_BASE_URL` must remain paper-only. The binding is checked against the authenticated
paper account on each active tick. Identifiers/credentials never enter config snapshots or reports;
SQLite uses only a one-way account scope. No live trading endpoint is supported.
Use a dedicated scored paper account, with no other orders, holdings outside the universe, or
manual activity. Do not reset, replace, or lose the database during the trial. Restoring an old
backup may lose submitted intents: reconcile with the broker before resuming.

The configured start is New York midnight. Cutoff is New York midnight **35 calendar days later**,
exclusive; the NYSE calendar selects the final eligible session. Decisions start at 09:45;
recovery and submissions stop at 10:45 by default, or earlier at session close/cutoff. An offline
host does not backfill trades. Missing sessions are reported. The start date, scored configuration,
baseline equity and cutoff are persisted; changing scored settings requires a separate trial.
The kill switch can be changed without replacing the trial. It blocks new submissions, not orders
already accepted at the broker. Reconciliation continues while it is enabled.

## One-time paper verification (operator authorization and credentials required)

Use a **different Alpaca paper account** to avoid contaminating scored holdings, orders, or equity.
The verification tool refuses matching verification/scored bindings and refuses the trial DB path.
Create `/etc/tradingbot/verification.env` using the same protected-file commands, and privately enter:

- `ALPACA_API_KEY`, `ALPACA_SECRET_KEY`, `ALPACA_ACCOUNT_ID`: verification account credentials/binding.
- `ALPACA_SCORED_ACCOUNT_ID`: the distinct intended scored account binding.

During an open regular session between 09:45 and 10:45 New York, authorize this explicit command:

```bash
sudo -u tradingbot /opt/tradingbot/.venv/bin/python -B -m tradingbot.paper_verify \
  --config /etc/tradingbot/trial.yaml --env-file /etc/tradingbot/verification.env \
  --state /var/lib/tradingbot/verification.sqlite --submit
```

This queries account binding, open orders, and client-ID lookup, then persists and submits **one
$10 buy of the first baseline-universe symbol**. Repeat the identical command until it reports
`filled`; accepted legs are looked up rather than resubmitted. `filled` requires broker-reported
quantity/price and a subsequent lookup confirming the fill. Timeout/unknown outcomes halt the
verification session; investigate rather than deleting its database. Remove `--submit` to perform
read-only broker reconciliation after submission. No scored trial state is written. The verification
position remains only in the separate verification account.

Confirm the scored account binding independently against its dashboard when entering its protected
configuration. The first active trial tick authenticates it before creating any scored order plan.
Real API response semantics, paper execution and historical closing equity still require this live
verification; fake tests are not broker certification.

## Supervision and activation (operator required)

The timer polls every five minutes. The ledger makes only one decision per eligible session;
off-window ticks reconcile and retrieve historical closing marks. Early closes and DST come from
the NYSE calendar and New York timezone. HTTP calls have connect/read bounds; systemd kills an
overlong tick after 180 seconds. Its durable attempting markers make the next tick reconcile first.

Install an executable `/etc/tradingbot/alert-hook` owned by root, readable/executable by `tradingbot`.
It must read a small sanitized JSON event from stdin and deliver to your chosen alert service;
return nonzero on delivery failure. Store any delivery credentials privately on the host. The
repository supplies no delivery credentials or live destination. Without the hook, alerts remain in
the private outbox and systemd journal: **do not activate unattended operation until delivery works**.

```bash
sudo install -m 0644 deploy/systemd/tradingbot.service deploy/systemd/tradingbot.timer deploy/systemd/tradingbot-alert.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemd-analyze verify /etc/systemd/system/tradingbot.service /etc/systemd/system/tradingbot.timer /etc/systemd/system/tradingbot-alert.service
sudo systemd-analyze calendar '*-*-* *:00/5:00 America/New_York'
# This intentionally invokes the host-configured external alert hook:
sudo systemctl start tradingbot-alert.service
# Activate only after paper verification and independent monitoring are ready:
sudo systemctl enable --now tradingbot.timer
systemctl list-timers tradingbot.timer
sudo journalctl -u tradingbot.service -u tradingbot-alert.service --since today
```

A tick may submit eligible orders once the start date/window is reached. Routine ticks are quiet.
Definitive rejection, unresolved outcomes and exhausted failures return nonzero, trigger systemd
failure notification, and write `paper-trial-artifacts/alert.json`. Successfully delivered alerts
are deduplicated by trial/session/reason; failed delivery is retried on later failures. A process
crash/timeout also triggers the supervisor alert hook even if Python could not write an outbox.
Host restarts automatically resume polling. Do not enable the service as a second boot job; enable
only its timer. Change `trial.armed` to false or stop the timer to disarm new trial ticks, but use
broker-side controls for already accepted orders. Preserve state when restarting.

## Independent monitor (must run off the trading host)

Export/read `/var/lib/tradingbot/paper-trial-artifacts/heartbeat.json` over an authenticated channel
such as read-only SSH. It contains version, trial name, UTC-offset timestamp, current outcome and
per-session outcomes, with no account identifiers. Never expose SQLite or credential files.
The external monitor must treat connection failure as failure. Example on the independent host:

```bash
ssh -o BatchMode=yes -o ConnectTimeout=10 tradingbot-monitor@TRADING_HOST \
  cat /var/lib/tradingbot/paper-trial-artifacts/heartbeat.json > /tmp/trial-heartbeat.json && \
python -m tradingbot.monitor --heartbeat /tmp/trial-heartbeat.json --start "$TRIAL_START" --name paper-trial
```

Alert on **any nonzero result from the whole command**, using the independent monitor's own delivery
channel. Run every five minutes. A heartbeat older than ten minutes fails; by 10:50 New York each
expected session must be `filled`, `no_trade`, or `risk_halt`. A fresh heartbeat with pending or
missing session work is not healthy. Holidays require no trading outcome. After cutoff the monitor
also expects automatic report completion. Test disconnecting the host and blocking a session before
activation. `risk_halt` is visible and normal for an intentional kill switch; missing risk inputs
produce an operational failure, not a healthy risk halt.

## Persistence, reporting, and acceptance evidence

Back up all of `/var/lib/tradingbot` consistently using SQLite's backup API (or while the service is
stopped), plus protected host configuration and the reviewed source/environment. Keep a single host
and a single explicit `/var/lib/tradingbot/trial.sqlite` path. The adjacent flock serializes ticks;
the composite SQLite session primary key scopes claims to trial/account/session. Legacy SQLite
run-log tables are retained and migrated additively, and never suppress trial sessions.

A valid launch has: authenticated paper binding, one durable session plan, unique stable client IDs,
actual filled quantities/average prices, no replay on service restart, and a fresh externally observed
heartbeat with a completed decision. Verify the kill switch, recovery deadline and alert delivery
with fake/offline tests first. Do not inject real ambiguous submissions deliberately.

Daily account-equity marks are retrieved at least 15 minutes after the exchange close, including
early closes. The final result uses **the last eligible session's historical closing equity**, which
includes open positions; a later live account value is never substituted. Account activities are
paginated to classify external cash flows. Unsupported/ambiguous activities, missing marks, missing
baseline, or pending order outcomes are explicitly flagged. Dollar P&L subtracts net external flows;
percent is that adjusted dollar P&L divided by initial equity, not a time-weighted return. Prefer no
external flows during the scored trial. Confirm daily valuation timestamps and activity classification
against Alpaca once; unavailable valuation data produces `UNAVAILABLE`, not invented P&L.

After cutoff, leave the timer running for reconciliation/report recovery. One report artifact is
updated until complete, then retained at:

```
/var/lib/tradingbot/paper-trial-artifacts/final-report.md
```

It includes starting/ending equity, adjusted paper P&L, cash flows, execution snapshots, missed and
unresolved sessions, and missing valuations. Retrieve it over the same private channel. No automatic
liquidation occurs at cutoff. Pending fills are still reconciled. After the final report and all
orders are verified, the operator may disable the timer and archive the private state.

The independent monitor needs this source and its Python dependencies on the separate monitoring
host, or an equivalent implementation of the documented heartbeat contract. API valuation request
parameters follow [Alpaca's portfolio-history reference](https://docs.alpaca.markets/us/reference/getaccountportfoliohistory-1).
Boundary-date cash movements without exact times and unclassified account activities leave P&L
unverified for review. A baseline first captured after the first eligible session also leaves scored
P&L unavailable; the bot does not label a shorter interval as the complete five-week trial.
