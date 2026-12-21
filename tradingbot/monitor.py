"""Independent monitor check. An unavailable heartbeat is a failure, not a healthy host."""
from datetime import date, datetime, time, timedelta, timezone
import json
from pathlib import Path

from tradingbot.sessions import NY, trial_bounds


def check(heartbeat, start, name, now, deadline=time(10, 45)):
    begin, cutoff, days = trial_bounds(start)
    if now < begin:
        return True
    if (heartbeat.get('version') != 1 or heartbeat.get('trial') != name
            or abs((now - datetime.fromisoformat(heartbeat['observed_at'])).total_seconds()) > 600):
        return False
    sessions = {row['day']: row for row in heartbeat.get('sessions', [])}
    for stamp in days.index:
        due = datetime.combine(stamp.date(), deadline, NY) + timedelta(minutes=5)
        if now >= due:
            row = sessions.get(stamp.date().isoformat(), {})
            if row.get('status') not in {'filled', 'no_trade', 'risk_halt'}:
                return False
    if now >= cutoff + timedelta(minutes=30) and heartbeat.get('status') != 'finished':
        return False
    return heartbeat.get('status') != 'failed'


def main():
    import argparse
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--heartbeat', required=True)
    parser.add_argument('--start', required=True, type=date.fromisoformat)
    parser.add_argument('--name', required=True)
    parser.add_argument('--deadline', default='10:45', type=time.fromisoformat)
    args = parser.parse_args()
    try:
        healthy = check(json.loads(Path(args.heartbeat).read_text()), args.start, args.name,
                        datetime.now(timezone.utc), args.deadline)
    except Exception:
        healthy = False
    if not healthy:
        print('Trading trial heartbeat missing, stale, failed, or session incomplete.')
    return 0 if healthy else 2


if __name__ == '__main__':
    raise SystemExit(main())
