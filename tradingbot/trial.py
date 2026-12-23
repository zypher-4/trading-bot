"""One supervised trial tick: reconcile first, decide once, submit durable intents safely."""
from datetime import datetime, time, timezone
import hashlib
import json
import math

from tradingbot.broker import AlpacaBroker, DefinitiveRejection, TransientRejection
from tradingbot.data import fetch_market_data
from tradingbot.portfolio import Order, build_orders
from tradingbot.risk import apply_order_risk, apply_weight_risk
from tradingbot.sessions import NY, previous_session, schedule, submission_window, trial_bounds
from tradingbot.strategies.loader import load_strategy
from tradingbot.trial_report import capture_marks, generate_report
from tradingbot.trial_store import AlreadyRunning, CheckpointError, TrialStore, atomic_write, execution_lock

ACTIVE = {'accepted', 'new', 'pending_new', 'accepted_for_bidding', 'pending_cancel', 'pending_replace',
          'partially_filled', 'done_for_day', 'stopped', 'suspended', 'calculated'}
TERMINAL = {'filled', 'rejected', 'canceled', 'expired', 'replaced', 'blocked', 'not_submitted'}
KNOWN = ACTIVE | TERMINAL


class TrialFailure(RuntimeError):
    """Only fixed, non-sensitive reason codes cross the CLI/log boundary."""


def config_digest(cfg):
    raw = cfg.snapshot()
    # Logging location and the emergency kill switch may change without replacing order intents.
    raw.pop('logging')
    raw['risk'].pop('kill_switch')
    return hashlib.sha256(json.dumps(raw, sort_keys=True).encode()).hexdigest()


def require_account(account):
    if (account.prior_close_equity is None or not math.isfinite(account.prior_close_equity)
            or account.prior_close_equity <= 0 or not math.isfinite(account.equity) or account.equity <= 0
            or not math.isfinite(account.cash) or account.buying_power is None
            or not math.isfinite(account.buying_power)
            or any(not math.isfinite(v) or v < 0 for v in account.positions.values())):
        raise TrialFailure('account_risk_data_unavailable')


def accept_observation(store, row, obs, now):
    if obs.status not in KNOWN - {'blocked', 'not_submitted'}:
        raise TrialFailure('unrecognized_order_status')
    store.state(row['client_id'], obs.status, now, obs)


def unresolved(store, row, now):
    store.state(row['client_id'], 'unknown', now)
    store.update_session(row['day'], now, halted=1, status='unresolved', reason='unknown_broker_outcome')


def reconcile(store, broker, now):
    for row in store.intents():
        if row['state'] in ACTIVE | {'submitting', 'unknown'}:
            try:
                obs = broker.lookup_order(row['client_id'])
                if obs is None:
                    unresolved(store, row, now)
                else:
                    accept_observation(store, row, obs, now)
            except Exception:
                unresolved(store, row, now)


def summarize(store, day, now, deadline):
    session = store.session(day)
    rows = store.intents(day)
    states = [row['state'] for row in rows]
    if session['halted']:
        status = 'unresolved' if any(s in {'unknown', 'submitting'} for s in states) else 'failed'
    elif not session['planned']:
        late = now.astimezone(NY).date().isoformat() > day or now.astimezone(NY).time() >= deadline
        status = 'missed' if late else session['status']
    elif not states:
        status = 'risk_halt' if session['decision'] == 'risk_halt' else 'no_trade'
    elif any(s in {'unknown', 'submitting'} for s in states):
        status = 'unresolved'
    elif any(s in ACTIVE for s in states):
        status = 'pending'
    elif any(s in {'planned', 'retryable'} for s in states):
        status = 'retrying'
    elif all(s == 'filled' for s in states):
        status = 'filled'
    elif all(s == 'rejected' for s in states):
        status = 'rejected'
    elif all(s == 'blocked' for s in states):
        status = 'risk_halt'
    elif all(s == 'not_submitted' for s in states):
        status = 'missed'
    else:
        status = 'mixed'
    store.update_session(day, now, status=status)
    return status


def expire_unsubmitted(store, cfg, now):
    today = now.astimezone(NY).date().isoformat()
    for row in store.intents():
        if row['state'] in {'planned', 'retryable'} and (row['day'] < today or
                not submission_window(now, cfg.trial.start, cfg.trial.recovery_deadline)):
            store.state(row['client_id'], 'not_submitted', now)
    for session in store.sessions():
        summarize(store, session['day'], now, cfg.trial.recovery_deadline)


def retry_failure(store, day, cfg, now, code):
    session = store.session(day)
    failures = session['failures'] + 1
    exhausted = (failures >= cfg.trial.max_attempts or
                 not submission_window(now, cfg.trial.start, cfg.trial.recovery_deadline))
    store.update_session(day, now, failures=failures, status='failed' if exhausted else 'retrying',
                         halted=int(exhausted), reason=code)
    return 'failed' if exhausted else 'retrying'


def plan_session(store, broker, cfg, day, clock, downloader):
    now = clock()
    if cfg.risk.kill_switch:
        account = broker.get_account()
        require_account(account)
        store.plan(day, [], account.equity, now, 'risk_halt')
        store.update_session(day, now, status='risk_halt', reason='kill_switch')
        return
    if broker.get_open_orders():
        raise TrialFailure('unowned_open_orders')
    if not broker.regular_session_open(clock()):
        raise TrialFailure('regular_session_unverified')
    data = fetch_market_data(cfg.universe, cfg.data, now=now, downloader=downloader)
    if data.as_of.isoformat() != store.session(day)['signal_day']:
        raise TrialFailure('previous_session_bar_missing')
    account = broker.get_account()
    require_account(account)
    if any(t not in cfg.universe and abs(v) > .01 for t, v in account.positions.items()):
        raise TrialFailure('positions_outside_trial_universe')
    signals = load_strategy(cfg.strategy).generate_signals(data)
    weights = apply_weight_risk(signals, cfg.universe, cfg.risk).weights
    orders = build_orders(weights, account, cfg.orders)
    risk = apply_order_risk(orders, account, cfg.risk)
    decision = 'risk_halt' if risk.blocked else ('trade' if risk.approved else 'no_trade')
    # Baseline and complete plan commit together, before the first possible POST.
    store.plan(day, risk.approved, account.equity, clock(), decision)
    if risk.blocked:
        store.update_session(day, clock(), reason='daily_loss_limit')


def submit_plan(store, broker, cfg, day, clock, *, submission_day=None):
    for row in store.intents(day):
        if row['state'] not in {'planned', 'retryable'}:
            continue
        session = store.session(day)
        if session['halted']:
            return
        if cfg.risk.kill_switch:
            store.state(row['client_id'], 'blocked', clock())
            store.update_session(day, clock(), decision='risk_halt', reason='kill_switch')
            continue
        order = Order(**json.loads(row['order_json']))
        sells = [r for r in store.intents(day) if json.loads(r['order_json'])['side'] == 'sell']
        if order.side == 'buy' and any(r['state'] != 'filled' for r in sells):
            if any(r['state'] in TERMINAL - {'filled'} for r in sells):
                store.state(row['client_id'], 'blocked', clock())
                store.update_session(day, clock(), decision='risk_halt', reason='sale_not_filled')
                continue
            return  # reconcile pending sale on the next tick before funding buys
        try:
            account = broker.get_account()  # refreshed for every leg, including after each sale
            require_account(account)
            risk = apply_order_risk([order], account, cfg.risk)
            if not risk.approved:
                store.state(row['client_id'], 'blocked', clock())
                store.update_session(day, clock(), decision='risk_halt', reason='daily_loss_limit')
                continue
            order = risk.approved[0]
            # Never silently change the persisted intent's size after planning.
            if order.notional != json.loads(row['order_json'])['notional']:
                store.state(row['client_id'], 'blocked', clock())
                store.update_session(day, clock(), decision='risk_halt', reason='position_changed')
                continue
            if order.side == 'buy':
                available = min(account.cash, account.buying_power) - account.equity * cfg.risk.cash_buffer
                if order.notional > available + .01:
                    raise TrialFailure('buying_power_unavailable')
            if not broker.regular_session_open(clock()):
                raise TrialFailure('regular_session_unverified')
        except Exception as exc:
            code = str(exc) if isinstance(exc, TrialFailure) else 'account_refresh_unavailable'
            retry_failure(store, day, cfg, clock(), code)
            return
        # Final local check follows all reads and precedes the durable attempting marker and POST.
        if (not submission_window(clock(), cfg.trial.start, cfg.trial.recovery_deadline)
                or (submission_day is not None and clock().astimezone(NY).date() != submission_day)):
            return
        store.state(row['client_id'], 'submitting', clock(), attempt=True)
        # Ephemeral runners must publish baseline, complete plan and attempting marker remotely.
        # This is deliberately OUTSIDE the POST exception handler: checkpoint failure is not
        # a broker outcome and must never cause a POST, retry, or lookup-based resubmission.
        store.checkpoint()
        if (not submission_window(clock(), cfg.trial.start, cfg.trial.recovery_deadline)
                or (submission_day is not None and clock().astimezone(NY).date() != submission_day)):
            store.state(row['client_id'], 'not_submitted', clock())
            return
        try:
            observation = broker.submit_intent(order, row['client_id'])
        except DefinitiveRejection:
            store.state(row['client_id'], 'rejected', clock())
            continue
        except TransientRejection:
            if row['attempts'] + 1 >= cfg.trial.max_attempts:
                store.state(row['client_id'], 'rejected', clock())
            else:
                store.state(row['client_id'], 'retryable', clock())
            return
        except Exception:
            # An exception/timeout/5xx is NOT a rejection. A 404 here is NOT proof of non-acceptance.
            try:
                observation = broker.lookup_order(row['client_id'])
                if observation is None:
                    unresolved(store, row, clock())
                    return
            except Exception:
                unresolved(store, row, clock())
                return
        try:
            accept_observation(store, row, observation, clock())
        except Exception:
            # A crash or SQLite failure here leaves 'submitting' durably recoverable.
            raise TrialFailure('submission_recording_failed') from None


def run_trial(cfg, secrets, *, now=None, downloader=None, broker=None, clock=None, checkpoint=None):
    from tradingbot.pipeline import RunResult
    clock = clock or ((lambda: now) if now is not None else (lambda: datetime.now(timezone.utc)))
    result = RunResult(0, 'trial', 'failed', account_source='alpaca_paper')
    path = cfg.logging.resolved_db_path
    artifacts = path.parent / (cfg.trial.name + '-artifacts')
    store = None
    reason = None
    try:
        if not cfg.trial.armed or cfg.execution.dry_run or cfg.trial.start is None:
            raise TrialFailure('trial_not_armed')
        with execution_lock(path):
            try:
                current = clock()
                begin, cutoff, days = trial_bounds(cfg.trial.start)
                day = current.astimezone(NY).date()
                result.as_of = previous_session(day)
                # Before the start there is no trial execution state and no broker access.
                if current < begin:
                    result.status = 'waiting'
                    return result
                if not secrets.account_id or not secrets.has_alpaca_keys:
                    raise TrialFailure('paper_authentication_required')
                broker = broker or AlpacaBroker(cfg.broker, secrets)
                if broker.name != 'alpaca_paper':
                    raise TrialFailure('paper_authentication_required')
                scope = broker.authenticate(secrets.account_id.get_secret_value())
                store = TrialStore(path, cfg.trial.name, scope, checkpoint=checkpoint)
                store.ensure_trial(begin, cutoff, config_digest(cfg))
                reconcile(store, broker, current)
                expire_unsubmitted(store, cfg, current)
                today = schedule(day, day)
                if current >= cutoff:
                    result.status = 'finished'
                elif today.empty:
                    result.status = 'holiday'
                elif current.astimezone(NY).time() < time(9, 45):
                    result.status = 'waiting'
                else:
                    day_key = day.isoformat()
                    session = store.claim(day_key, result.as_of.isoformat(), current)
                    if not submission_window(current, cfg.trial.start, cfg.trial.recovery_deadline):
                        result.status = summarize(store, day_key, current, cfg.trial.recovery_deadline)
                    elif any(r['state'] in {'unknown', 'submitting'} for r in store.intents()):
                        store.update_session(day_key, current, halted=1, status='unresolved',
                                             reason='previous_outcome_unresolved')
                        result.status = 'unresolved'
                    else:
                        try:
                            if not session['planned'] and not session['halted']:
                                plan_session(store, broker, cfg, day_key, clock, downloader)
                            if not store.session(day_key)['halted']:
                                submit_plan(store, broker, cfg, day_key, clock)
                            result.status = summarize(store, day_key, clock(), cfg.trial.recovery_deadline)
                        except CheckpointError:
                            raise
                        except Exception as exc:
                            code = str(exc) if isinstance(exc, TrialFailure) else 'session_dependency_unavailable'
                            result.status = retry_failure(store, day_key, cfg, clock(), code)
                # Read-only broker accounting continues outside the submission window and cutoff.
                try:
                    capture_marks(store, broker, days, clock())
                except Exception:
                    pass  # Missing marks remain explicit and are retried, never replaced by live equity.
                if clock() >= cutoff:
                    report = generate_report(store, broker, days, clock(), artifacts)
                    if not report['final']:
                        result.status, reason = 'failed', 'final_report_incomplete'
                bad = {'failed', 'unresolved', 'rejected', 'mixed', 'missed'}
                if result.status in bad or (result.status in {'pending', 'retrying'} and
                        not submission_window(clock(), cfg.trial.start, cfg.trial.recovery_deadline)):
                    reason = reason or 'session_requires_attention'
                    result.failure_reason = reason
                    result.status = 'failed'
            finally:
                # A complete per-session map lets an independent monitor distinguish liveness from completion.
                heartbeat = {'version': 1, 'trial': cfg.trial.name, 'observed_at': clock().isoformat(),
                             'status': result.status, 'reason': reason,
                             'sessions': [{k: row[k] for k in ('day', 'status', 'decision', 'reason', 'updated')}
                                          for row in store.sessions()] if store else [],
                             'report': str(artifacts / 'final-report.md')}
                atomic_write(artifacts / 'heartbeat.json', json.dumps(heartbeat, sort_keys=True))
                if store:
                    store.close()
                    store = None
    except AlreadyRunning:
        result.status = 'busy'
    except Exception as exc:
        result.status = 'failed'
        reason = 'durable_checkpoint_failed' if isinstance(exc, CheckpointError) else 'trial_operation_failed'
        result.failure_reason = reason
        try:
            heartbeat = json.loads((artifacts / 'heartbeat.json').read_text())
        except (OSError, ValueError):
            heartbeat = {'version': 1, 'trial': cfg.trial.name, 'sessions': []}
        heartbeat.update(status='failed', reason=reason, observed_at=clock().isoformat())
        atomic_write(artifacts / 'heartbeat.json', json.dumps(heartbeat, sort_keys=True))
    if result.status == 'failed':
        reason = reason or 'trial_operation_failed'
        result.failure_reason = reason
        atomic_write(artifacts / 'alert.json', json.dumps({'trial': cfg.trial.name, 'reason': reason,
                     'session': clock().astimezone(NY).date().isoformat(), 'observed_at': clock().isoformat()}))
    return result
