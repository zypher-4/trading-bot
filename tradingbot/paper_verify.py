"""Explicit one-time order-lifecycle verification on a DIFFERENT paper account."""
from datetime import datetime, timezone
from pathlib import Path

from tradingbot.broker import AlpacaBroker
from tradingbot.config import load_config, load_secrets
from tradingbot.portfolio import Order
from tradingbot.sessions import NY, trial_bounds
from tradingbot.trial import accept_observation, reconcile, require_account, submit_plan, summarize
from tradingbot.trial_store import TrialStore, execution_lock


def verify_paper(cfg, secrets, state_path, *, submit=False, broker=None, clock=None, checkpoint=None,
                 submission_day=None):
    clock = clock or (lambda: datetime.now(timezone.utc))
    if submit and submission_day is not None and clock().astimezone(NY).date() != submission_day:
        raise ValueError('Verification submission date mismatch')
    if (not secrets.has_alpaca_keys or not secrets.account_id or not secrets.scored_account_id
            or secrets.account_id.get_secret_value().casefold() == secrets.scored_account_id.get_secret_value().casefold()):
        raise ValueError('Verification requires distinct verification and scored paper account bindings')
    state_path = Path(state_path)
    if not state_path.is_absolute() or state_path.resolve() == cfg.logging.resolved_db_path.resolve():
        raise ValueError('Verification requires a separate absolute SQLite path')
    broker = broker or AlpacaBroker(cfg.broker, secrets)
    if broker.name != 'alpaca_paper':
        raise ValueError('Authenticated paper account required')
    with execution_lock(state_path):
        scope = broker.authenticate(secrets.account_id.get_secret_value())
        store = TrialStore(state_path, 'verification', scope, checkpoint=checkpoint)
        try:
            if store.db.execute("SELECT 1 FROM trials WHERE name='verification' AND scope<>?", (scope,)).fetchone():
                raise ValueError('Verification account binding changed; preserve existing order')
            old = store.trial()
            start = datetime.fromisoformat(old['start']).astimezone(NY).date() if old else clock().astimezone(NY).date()
            begin, cutoff, _ = trial_bounds(start)
            store.ensure_trial(begin, cutoff, 'paper-lifecycle-verification-v1')
            account = broker.get_account()
            require_account(account)
            broker.get_open_orders()  # exercises the actual open-order API and model mapping
            day = start.isoformat()
            store.claim(day, day, clock())
            if not store.session(day)['planned']:
                store.plan(day, [Order(cfg.universe[0], 'buy', 10., 0., .0001)], account.equity, clock(), 'trade')
            if len(store.intents()) != 1:
                raise ValueError('Verification requires exactly one persisted order')
            # Probe lookup before POST as well as on every restart, including accepted/filled legs.
            intent = store.intents(day)[0]
            found = broker.lookup_order(intent['client_id'])
            if found and intent['state'] == 'planned':
                raise ValueError('Unexpected existing verification order; manual review required')
            if found and intent['attempts']:
                accept_observation(store, intent, found, clock())
            reconcile(store, broker, clock())
            intent = store.intents(day)[0]
            # One POST for the entire verification ledger, including transient rejections.
            # A persisted attempting marker is never permission to submit again.
            if intent['attempts'] and intent['state'] == 'retryable':
                store.state(intent['client_id'], 'rejected', clock())
            if intent['state'] == 'filled' and store.session(day)['halted']:
                store.update_session(day, clock(), halted=0)
            if (submit and not intent['attempts'] and not store.session(day)['halted']
                    and clock().astimezone(NY).date() == start):
                verification_cfg = cfg.model_copy(update={
                    'trial': cfg.trial.model_copy(update={'armed': True, 'name': 'verification',
                                                          'start': start, 'max_attempts': 1})})
                submit_plan(store, broker, verification_cfg, day, clock, submission_day=submission_day or start)
            status = summarize(store, day, clock(), cfg.trial.recovery_deadline)
            if status == 'filled':
                # Confirm the final fill is also retrievable by the persisted client ID.
                observed = broker.lookup_order(intent['client_id'])
                if observed is None or observed.status != 'filled' or float(observed.filled_qty) <= 0:
                    raise ValueError('Fill reconciliation not verified')
            return status
        finally:
            store.close()


def main():
    import argparse
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--config', required=True)
    parser.add_argument('--env-file', required=True)
    parser.add_argument('--state', required=True)
    parser.add_argument('--submit', action='store_true', help='explicitly allow one $10 paper verification order')
    args = parser.parse_args()
    try:
        status = verify_paper(load_config(args.config), load_secrets(args.env_file), args.state, submit=args.submit)
    except Exception:
        print('Paper verification failed; inspect configuration and private verification state.')
        return 1
    print('Paper verification: ' + status)
    return 0 if status == 'filled' else 1


if __name__ == '__main__':
    raise SystemExit(main())
