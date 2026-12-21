"""NYSE session boundaries. All deadlines are New York wall times, including DST."""
from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo

from tradingbot.data import _nyse

NY = ZoneInfo('America/New_York')


def midnight(day: date) -> datetime:
    return datetime.combine(day, time(), NY)


def schedule(start: date, end: date):
    return _nyse().schedule(start_date=start, end_date=end)


def previous_session(day: date) -> date:
    return schedule(day - timedelta(days=20), day - timedelta(days=1)).index[-1].date()


def trial_bounds(start: date):
    cutoff = midnight(start + timedelta(weeks=5))
    days = schedule(start, cutoff.date() - timedelta(days=1))
    return midnight(start), cutoff, days


def submission_window(now: datetime, start: date, deadline: time) -> bool:
    if now.tzinfo is None:
        raise ValueError('Aware clock required')
    local = now.astimezone(NY)
    begin, cutoff, _ = trial_bounds(start)
    day = schedule(local.date(), local.date())
    return bool(begin <= now < cutoff and not day.empty
                and time(9, 45) <= local.time() < deadline
                and day.iloc[0].market_open <= now < day.iloc[0].market_close)
