# Trading Bot

A daily **paper trading** bot with a pluggable strategy layer and an independent risk layer, built as a
portfolio project for finance and risk roles. Paper trading on Alpaca only: live trading is out of scope
and is blocked in code. Dry run is the default.

## How a run works

```
data.py ──> strategy ──> risk (weights) ──> portfolio.py ──> risk (orders) ──> broker.py / dry-run
 MarketData   {ticker: w}   adjusted {t: w}    proposed orders   approved orders    fills
                                    └──────────── every stage writes to run_log.py ───────────┘
```

| Module | Responsibility |
|---|---|
| `config.py` | Validated `config.yaml` (unknown keys rejected) plus secrets from `.env`. |
| `data.py` | Daily bars from yfinance. Completed bars only, retries, fails cleanly on gaps or stale data. |
| `strategies/` | Abstract `Strategy`, a loader by config name, and the `sma_trend` baseline. |
| `risk.py` | Pure functions with the final word. Every change is recorded with a rule name and reason. |
| `portfolio.py` | Target weights plus holdings become fractional notional orders, sells first. |
| `broker.py` | alpaca-py wrapper with layered paper-only guards, and a simulated account. |
| `run_log.py` | SQLite log of every run, including failed ones. |
| `pipeline.py` | Orchestrates one run. No business logic. |

## Risk layer

Weight stage, in order: kill switch, sanitize (unknown tickers, NaN/inf), long only, per-position cap,
total exposure cap (the tighter of `max_total_exposure` and `1 - cash_buffer`, scaled proportionally).
Order stage: kill switch blocks everything, and a daily loss breach (equity vs prior close) switches to
reduce-only mode: sells allowed, buys blocked. With no account data the check is logged as skipped, never
silently passed.

## Safety

Paper only, enforced in layers: config validation, the broker re-checking config, `ALPACA_BASE_URL`, and
the key prefix (`PK`), and the client is always built with `paper=True`. Any failure raises before a client
exists. Keys live only in `.env`, are held as `SecretStr`, and never reach the log or config snapshot.

## Setup

```bash
conda create -n tradingbot python=3.12
conda activate tradingbot
pip install -r requirements.txt
cp .env.example .env          # optional: add Alpaca PAPER keys. Without keys a simulated account is used.
```

## Usage

```bash
python -m tradingbot                    # one run; dry run unless config.yaml says execution.dry_run: false
python -m tradingbot --config path.yaml
python -m pytest                        # tests use synthetic data, no network
```

Sample dry-run output:

```
Run 1 [dry_run]: SUCCESS
  data as of 2026-12-02, portfolio value $100,000.00
  proposed 2, approved 2, blocked 0
  WOULD BUY IWM $12,500.00
  WOULD BUY XLF $12,500.00
```

Inspect the log: `sqlite3 data/runs.db "SELECT run_id, timestamp, mode, status FROM runs"`.
Tables: `runs`, `signals`, `adjustments`, `orders`, `fills`, all keyed by `run_id`. Run status is `success`, `failed` or `skipped`.

## Idempotent live runs

A non dry run trades once per completed data date. It is skipped (status `skipped`, reason in the log) if a
paper run already traded for that date, or if Alpaca still has open orders. Dry runs are never blocked. The
CLI summary and `runs.account_source` show whether a run used `alpaca_paper` or the `simulated` account.

## Adding a strategy

Create `tradingbot/strategies/<name>.py` with exactly one concrete `Strategy` subclass, then set
`strategy.name: <name>` in `config.yaml`. No other file changes. A strategy takes `MarketData` and returns
`{ticker: target_weight}`; it never reads the account, places orders, or depends on risk rules.

## Data rules

Only completed bars: during a NYSE session (holidays and early closes from `pandas_market_calendars`) the
in-progress bar is dropped. Downloads retry with linear backoff. A missing, incomplete, stale, or gapped
ticker fails the run, which is logged with the reason and produces no orders.

## Limitations

* `sma_trend` is a baseline, not an alpha claim. It gives each uptrending ticker an equal 1/N slot.
* Daily bars via yfinance are not guaranteed to be tick-accurate; this is a pipeline and risk demo.
* Long only. Market orders at the next open are not simulated for fills in the simulated account.
* ML and LLM strategies are planned as future `Strategy` modules.

## Unattended five-week trial

Use the [deployment runbook](deploy/README.md) for armed paper execution, the separate-account
paper verification command, systemd supervision, and independent monitoring. The checked-in config
stays dry-run and unarmed. Real non-dry Alpaca execution now requires an armed, authenticated trial;
the earlier per-data-date guard remains only in the legacy simulation/preview pipeline.

The trial ledger commits session claims and client-ID order plans before submission, reconciles
unfinished intents after restart, and never treats an unknown POST outcome as rejection. It decides
once per NYSE session using the exact previous session's bar, submits only from 09:45 to 10:45 New
York, and stops after five calendar weeks. Accounting and final report generation continue afterward.
Raw broker exception text and account identifiers are excluded from trial output.

Run all tests offline, without broker access or ambient credentials:

```bash
conda run -n tradingbot python -B -m tests.run_offline
```

For the public portfolio repository on standard GitHub-hosted Linux runners, follow the
[GitHub Free setup runbook](deploy/GITHUB.md). The workflow is inert until explicitly armed through
repository variables. It restores SQLite from private, versioned Neon Postgres snapshots and requires a
verified remote checkpoint before every broker POST. Backups run within the New York submission
window; a free independent Healthchecks monitor detects missing completion even if Actions is down.
Final P&L is retained privately in Neon, never in GitHub logs, artifacts or caches. Do not run GitHub and systemd against the same
scored account.
