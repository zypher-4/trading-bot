"""Historical closing equity, cash-flow-adjusted paper P&L, and one report artifact."""
from datetime import datetime, timedelta
from decimal import Decimal
import json
import math

from tradingbot.sessions import NY
from tradingbot.trial_store import atomic_write


def capture_marks(store, broker, days, now):
    closed = days[days.market_close < now - timedelta(minutes=15)]
    known = {row['day'] for row in store.marks()}
    missing = [stamp.date().isoformat() for stamp in closed.index if stamp.date().isoformat() not in known]
    if not missing:
        return
    history = broker.closing_equities(closed.iloc[0].market_open.to_pydatetime(),
                                     closed.iloc[-1].market_close.to_pydatetime() + timedelta(seconds=1))
    stamps, equities = history['timestamp'], history['equity']
    if len(stamps) != len(equities) or history.get('timeframe') != '1D':
        raise RuntimeError('Invalid daily valuation data')
    for stamp, equity in zip(stamps, equities):
        when = datetime.fromtimestamp(stamp, NY)
        day = when.date().isoformat()
        if day not in missing or equity is None:
            continue
        close_at = closed.loc[day].market_close.to_pydatetime()
        # Never substitute a live, midnight, or intraday valuation for the closing mark.
        if abs((when - close_at).total_seconds()) > 1 or not math.isfinite(float(equity)) or float(equity) <= 0:
            continue
        store.mark(day, float(equity), close_at)


def generate_report(store, broker, days, now, artifact_dir):
    previous = store.report()
    if previous and previous['complete']:
        atomic_write(artifact_dir / 'final-report.md', render(json.loads(previous['body'])))
        return json.loads(previous['body'])
    trial = store.trial()
    sessions = {row['day']: dict(row) for row in store.sessions()}
    marks = {row['day']: row['equity'] for row in store.marks()}
    expected = [day.date().isoformat() for day in days.index]
    flags = []
    final_day = expected[-1]
    ending = marks.get(final_day)
    initial = trial['initial_equity']
    baseline_valid = initial is not None
    if ending is None:
        flags.append('MISSING_FINAL_CLOSING_EQUITY')
    if initial is None:
        flags.append('MISSING_STARTING_EQUITY')
    elif datetime.fromisoformat(trial['initial_at']).astimezone(NY).date().isoformat() != expected[0]:
        flags.append('LATE_STARTING_EQUITY')
        baseline_valid = False
    missing_marks = [day for day in expected if day not in marks]
    if missing_marks:
        flags.append('MISSING_DAILY_MARKS')
    fills = []
    for row in store.intents():
        order = json.loads(row['order_json'])
        fills.append({'session': row['day'], 'ticker': order['ticker'], 'side': order['side'],
                      'status': row['state'], 'filled_qty': row['filled_qty'], 'average_fill_price': row['avg_price']})
    failed_states = {'unresolved', 'failed', 'mixed', 'rejected', 'missed', 'pending', 'claimed', 'retrying'}
    session_results = [{'date': day, 'status': sessions.get(day, {}).get('status', 'missed'),
                        'decision': sessions.get(day, {}).get('decision'),
                        'reason': sessions.get(day, {}).get('reason')} for day in expected]
    unresolved = [row['date'] for row in session_results if row['status'] in failed_states]
    if unresolved:
        flags.append('MISSED_OR_UNRESOLVED_SESSIONS')
    flows = None
    if trial['initial_at']:
        try:
            flows = broker.cash_flows(datetime.fromisoformat(trial['initial_at']),
                                      days.iloc[-1].market_close.to_pydatetime())
        except Exception:
            flags.append('EXTERNAL_CASH_FLOWS_UNVERIFIED')
    net = sum((Decimal(row['amount']) for row in flows), Decimal(0)) if flows is not None else None
    pnl = (Decimal(str(ending)) - Decimal(str(initial)) - net
           if ending is not None and baseline_valid and initial and net is not None else None)
    report = {'trial': store.key[0], 'start': trial['start'], 'cutoff': trial['cutoff'],
              'valuation_session': final_day, 'valuation_time': days.iloc[-1].market_close.isoformat(),
              'valuation_source': 'Alpaca historical daily account equity, including open positions',
              'starting_equity': initial, 'ending_equity': ending,
              'net_external_cash_flows': str(net) if net is not None else None, 'external_cash_flows': flows,
              'paper_pnl_dollars': str(pnl.quantize(Decimal('.01'))) if pnl is not None else None,
              'paper_pnl_percent': str((pnl / Decimal(str(initial)) * 100).quantize(Decimal('.0001'))) if pnl is not None else None,
              'return_method': 'cash-flow-adjusted dollar P&L / starting equity; not time-weighted',
              'fills': fills, 'sessions': session_results, 'missing_daily_marks': missing_marks, 'flags': flags}
    # Keep one artifact current until valuation, flows and pending outcomes are resolved.
    active = any(row['status'] in {'pending', 'claimed', 'retrying', 'unresolved'} for row in session_results)
    active = active or any(row['status'] not in {'filled', 'rejected', 'canceled', 'expired', 'replaced',
                                                'blocked', 'not_submitted'} for row in fills)
    complete = pnl is not None and not missing_marks and not active
    report['final'] = complete
    store.save_report(json.dumps(report, sort_keys=True), complete, now)
    atomic_write(artifact_dir / 'final-report.md', render(report))
    return report


def render(report):
    value = lambda key: str(report[key]) if report[key] is not None else 'UNAVAILABLE'
    lines = ['# Alpaca paper trial report', '',
             f"Trial: {report['trial']}", f"Finalized: {report['final']}",
             f"Scoring interval: {report['start']} to {report['cutoff']} (exclusive)",
             f"Closing valuation: {report['valuation_session']} ({report['valuation_time']})", '',
             f"Starting equity: {value('starting_equity')}", f"Ending equity: {value('ending_equity')}",
             f"Net external cash flows: {value('net_external_cash_flows')}",
             f"Paper P&L: {value('paper_pnl_dollars')} ({value('paper_pnl_percent')}%)", '',
             report['valuation_source'], report['return_method'], '',
             'Flags: ' + (', '.join(report['flags']) or 'none'), '',
             '## External cash flows', '', json.dumps(report['external_cash_flows']), '',
             '## Sessions', '', '| Date | Outcome | Decision | Reason |', '|---|---|---|---|']
    lines += [f"| {r['date']} | {r['status']} | {r['decision'] or ''} | {r['reason'] or ''} |" for r in report['sessions']]
    lines += ['', '## Order execution snapshots', '', '| Session | Ticker | Side | Status | Filled qty | Average price |',
              '|---|---|---|---|---|---|']
    lines += [f"| {r['session']} | {r['ticker']} | {r['side']} | {r['status']} | {r['filled_qty']} | {r['average_fill_price'] or ''} |" for r in report['fills']]
    return '\n'.join(lines) + '\n'
