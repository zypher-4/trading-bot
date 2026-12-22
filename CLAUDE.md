# CLAUDE.md

Guidance for Claude Code sessions in this repo. Read this before changing anything.
The design below is deliberate. Keep it consistent unless the user asks to change it.

## Project

A daily paper trading bot, built as a portfolio project for finance and risk roles.
Code quality, clear structure, and the risk layer matter more than clever trading logic.

* Paper trading on Alpaca only. Live trading is out of scope and must stay impossible.
* Dry run is the default. It runs the full pipeline and logs orders without sending them.
* No ML model or LLM integration yet. Both will arrive later as new strategies.

## Environment

* Conda env `tradingbot` (Python 3.12). Run `conda activate tradingbot` first.
* Install with `pip` inside that env, and pin every new package in `requirements.txt`.
* Run from the repo root: `python -m pytest`, `python -m tradingbot.config`.
* The user commits to git themselves. Do not commit.

## Architecture

One run is a linear pipeline. Each stage depends only on the previous stage's output.

```
data.py ──> strategy ──> risk (weights) ──> portfolio.py ──> risk (orders) ──> broker.py / dry-run
 MarketData   {ticker: w}   adjusted {t: w}    proposed orders   approved orders    fills
                                    └──────────── every stage writes to run_log.py ───────────┘
```

| Module | Responsibility |
|---|---|
| `tradingbot/config.py` | Load and validate `config.yaml` (pydantic, unknown keys rejected) and secrets from `.env`. |
| `tradingbot/data.py` | Download daily bars with yfinance, keep completed bars only, retry, fail cleanly on gaps. |
| `tradingbot/strategies/` | `base.py` holds the abstract `Strategy`. One strategy per module. `loader.py` imports by config name. |
| `tradingbot/risk.py` | Independent risk layer. Can override any signal or order. Returns results plus reasons. |
| `tradingbot/portfolio.py` | Target weights plus current holdings become notional orders. Also defines the `Account` and `Order` types shared by risk and broker. |
| `tradingbot/broker.py` | alpaca-py wrapper with the paper-only guard. Simulated account when no keys are set. |
| `tradingbot/run_log.py` | SQLite run log. |
| `tradingbot/pipeline.py` | Orchestrates one run. Holds no business logic itself. |

## Strategy interface contract

```python
class Strategy(ABC):
    def __init__(self, **params): ...           # params come from config.strategy.params
    @abstractmethod
    def generate_signals(self, market_data: MarketData) -> dict[str, float]: ...
```

* **Input.** `MarketData` carries the as-of date and a close-price DataFrame of completed daily bars.
  Rows are dates, columns are tickers. It has no NaNs. New fields may be added for future strategies,
  but existing fields must not change meaning.
* **Output.** `{ticker: target_weight}`, as a fraction of account equity. A missing ticker means weight 0.
  Weights should sum to at most 1, and the remainder is cash.
* **No side effects.** A strategy never reads the account, places orders, or writes the log.
  It is deterministic for a given input.
* **Not a risk layer.** A strategy expresses intent. It must not depend on risk rules for correctness,
  and the risk layer must not depend on strategy internals.
* **Adding a strategy** means adding `tradingbot/strategies/<name>.py` with exactly one concrete
  `Strategy` subclass, then setting `strategy.name: <name>` in `config.yaml`.
  No other file may need editing. If one does, the design has drifted.

## Risk layer contract

The risk layer sits between strategy and broker and has the final word. Every change it makes is
recorded with a rule name and a human-readable reason, and those records go to the run log.

**Weight stage**, applied in this order:
1. Kill switch on: all targets become zero and no orders will be sent, sells included.
2. Sanitize: drop tickers outside the universe, and turn NaN or inf into 0.
3. Long only: clip negative weights to 0.
4. Position cap: clip each weight to `max_position_weight`. Trimmed weight stays in cash.
5. Exposure cap: if the sum exceeds `min(max_total_exposure, 1 - cash_buffer)`, scale all weights
   down proportionally.

**Order stage**, applied after order construction:
1. Kill switch on: block every order.
2. Daily loss limit breached means reduce-only mode. Daily P&L is current equity against prior-close
   equity. In reduce-only mode, sells that reduce exposure are allowed and all buys are blocked.
   The breach and every blocked order are logged with the reason. With no account data, the check is
   recorded as skipped, never silently passed.

Risk functions are pure. Inputs are weights or orders plus account state, and outputs are results
plus adjustment records. Anything in `risk.py` changes together with `tests/test_risk.py`.

## Account source

Every broker has a `name` that is the account source: `alpaca_paper` or `simulated`. It is shown in the
CLI summary and stored in `runs.account_source`, including for failed and skipped runs. Without Alpaca
keys the source is `simulated` (fresh in-memory account each run), so a portfolio value in the log is
only meaningful together with its source.

## Broker safety

Paper only, enforced in layers. Config validation requires `broker.paper: true` and the paper base URL.
The broker wrapper re-checks the config, checks `ALPACA_BASE_URL` if set, rejects keys that do not
look like paper keys (paper keys start with `PK`), and always builds the client with `paper=True`.
Any failure raises before a client exists. Never weaken or bypass these checks.

## Data rules

* Only completed daily bars. If a run happens during a NYSE session, drop that session's bar.
  Sessions come from `pandas_market_calendars`, which handles holidays and early closes.
* Download with retries (`data.max_retries`, linear backoff).
* If any ticker is still missing, incomplete, or stale after retries, the run fails cleanly.
  The run is logged with the reason and no orders are produced. Never trade on partial data.

## Orders

Fractional notional market orders, time in force `day`. Skip a trade if its notional is below
`orders.min_trade_notional` or its weight drift is below `orders.min_drift`. Sells come before buys.

## Idempotency (non dry runs only)

A non dry run trades at most once per completed data date. After data is fetched and before any
order is built, `pipeline.py` checks two things and records the run as `skipped` (with a `note`) if either hits:

1. The run log already has a `success` run with `mode = paper` and the same `data_date`. Note:
   `already traded for <date> (run <id>)`. Dry run, failed, and skipped runs never count.
2. The broker has open orders (`Broker.get_open_orders()`). Note: `open orders pending: ...` with each
   order listed. If the lookup itself fails, the run fails: never trade blind.

Dry runs are never blocked by either check and do not query open orders. A skipped run exits 0.

## Run log

SQLite at `logging.db_path`, default `data/runs.db`, which is git-ignored. A run is one-to-many:
signals, adjustments, orders, fills. Normalized tables keyed by `run_id` fit that shape better than CSV,
and SQLite needs no extra install. Each run row stores a timestamp, mode, status, failure reason,
a JSON config snapshot, the git commit hash ("uncommitted" if none), a data snapshot summary, and
portfolio value. Failed runs are logged too.
`runs.status` is `success`, `failed`, or `skipped`. Extra columns: `data_date` (the as-of date of the
data, the idempotency key), `note` (skip reason), `account_source`. Databases created before these
columns existed are migrated with `ALTER TABLE` when `RunLog` opens them.

## Conventions

* Type hints everywhere. `from __future__ import annotations` at the top of modules.
* Config models are frozen and reject unknown keys. Add new settings to both the model and `config.yaml`.
* Secrets live only in `.env` through `Secrets` (SecretStr). Never log, print, or snapshot them.
  Never ask the user to paste keys into chat.
* Use the `logging` module, not `print`, outside `__main__` blocks.
* Raise specific exceptions such as `ConfigError` and `DataError` with messages a human can act on.
* Tests use synthetic data and never hit the network or Alpaca.
* Prefer small pure functions over classes with hidden state, except at the I/O edges.

## Build status

- [x] Step 1: scaffolding, config loader with tests, CLAUDE.md
- [x] Step 2: data layer (completed bars, retries, fail-clean) with tests
- [x] Step 3: Strategy base, loader, `sma_trend` baseline with tests
- [x] Step 4: risk layer with tests
- [x] Step 5: order construction with tests
- [x] Step 6: broker wrapper with paper guard and simulated account, with tests
- [x] Step 7: SQLite run logger (config snapshot, git hash)
- [x] Step 8: pipeline and CLI, end-to-end dry run
- [x] Step 9: README

## Armed unattended trials

`trial.py` is the durable execution path for an armed, non-dry trial. `pipeline.run` delegates to it;
unarmed real Alpaca submission is refused. Keep the existing strategy/universe and dry-run default.
`trial_store.py` adds separate tables via the existing `RunLog` connection/migration. Legacy simulated
and dry runs never claim a trial session. Never delete/replace a trial database to recover a failure.

Commit the complete order plan and stable client IDs before any POST. A durable `submitting` marker
requires client-ID lookup on restart. A timeout/5xx/lookup failure is unknown, never a rejection;
404 after an attempted POST does not prove it was never accepted. Only a confirmed 429 is retryable.
The pinned SDK's automatic retries are disabled, with bounded connect/read timeouts. Observe the
host lock and atomic SQLite session key, and never replay accepted/filled/rejected legs.

All armed submissions require authenticated paper account binding, a fresh broker clock, the exact
previous NYSE session's bar, risk inputs including prior equity, and a final window/cutoff check.
Reports use historical daily closing account equity, never a later live-equity substitute. Persist
actual cumulative filled quantity and average price. Do not expose account bindings/scopes in output.
See `deploy/README.md` for host-only actions. Run `python -B -m tests.run_offline`; all new clients,
prices, ledgers, verification and alert-delivery tests must remain fake/offline.

## Ephemeral GitHub runners

`github_runner.py` reuses the trial engine and injects `TrialStore.checkpoint`. The `submitting`
marker, complete plan and baseline must be committed/acknowledged in private Neon storage BEFORE each
POST. A failed checkpoint raises `CheckpointError` outside the broker POST handler and stops the
runner. After acceptance, remote `submitting` is sufficient for another runner to reconcile without
local files. Do not depend on a final/always step, GitHub cache or artifacts for pre-POST durability.
`neon_state.py` uses consistent SQLite backups, transactional version checks and fresh read-back.
It requires a limited database role with TLS certificate verification and never resets a stream
implicitly. Keep trial, verification and synthetic storage-test streams separate. Public jobs are
restricted to canonical main with read-only repository permissions. Never upload state or reports
to Actions logs, summaries, artifacts or caches. All modes share one concurrency group.
Use `deploy/GITHUB.md` for the unarmed setup, Free limits, independent monitor and isolated smoke test.
