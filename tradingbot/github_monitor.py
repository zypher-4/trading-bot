"""Publish only sanitized heartbeat health to an independent Healthchecks.io check."""
import json
import re
import urllib.request

from tradingbot.monitor import check
from tradingbot.sessions import NY


class MonitorError(RuntimeError):
    pass


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def ping(url, *, healthy, payload, opener=None):
    # Treat the check URL as a secret capability. Never expose it through exceptions or logs.
    if not re.fullmatch(r'https://hc-ping\.com/[0-9a-fA-F-]{36}', url or ''):
        raise MonitorError('Independent monitor URL missing or invalid')
    target = url + ('' if healthy else '/fail')
    body = json.dumps(payload, sort_keys=True).encode()
    request = urllib.request.Request(target, data=body, headers={'Content-Type': 'application/json'}, method='POST')
    opener = opener or urllib.request.build_opener(NoRedirect())
    try:
        with opener.open(request, timeout=10) as response:
            if response.status != 200:
                raise ValueError('Monitor rejected heartbeat')
    except Exception:
        raise MonitorError('Independent monitor delivery unavailable') from None


def publish(heartbeat, cfg, now, url, *, durable, opener=None):
    # Pending work is not completion. Let backup triggers recover before the deadline.
    status = heartbeat.get('status')
    fatal = not durable or status == 'failed'
    local = now.astimezone(NY)
    if not fatal and status in {'pending', 'retrying', 'busy', 'waiting'} and local.time() < cfg.trial.recovery_deadline:
        return False
    healthy = durable and check(heartbeat, cfg.trial.start, cfg.trial.name, now, cfg.trial.recovery_deadline)
    if not fatal and not healthy and local.time() < cfg.trial.recovery_deadline:
        return False
    payload = {'trial': cfg.trial.name, 'status': 'complete' if healthy else 'failed',
               'session': local.date().isoformat(), 'durable': bool(durable)}
    ping(url, healthy=healthy, payload=payload, opener=opener)
    return True
