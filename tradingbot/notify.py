"""systemd failure hook. Delivery is configured on the host, never during tests."""
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
from datetime import datetime, timezone

from tradingbot.trial_store import atomic_write


def main():
    import argparse
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--artifacts', required=True, type=Path)
    parser.add_argument('--hook', default='/etc/tradingbot/alert-hook', type=Path)
    args = parser.parse_args()
    now = datetime.now(timezone.utc)
    event = {'reason': 'supervised_process_failed', 'session': now.date().isoformat(),
             'result': os.environ.get('MONITOR_SERVICE_RESULT', 'failed')}
    outbox = args.artifacts / 'alert.json'
    if outbox.exists() and abs(now.timestamp() - outbox.stat().st_mtime) < 240:
        event = json.loads(outbox.read_text())
    # Deduplicate only after successful delivery. A failed delivery is attempted next time.
    key = hashlib.sha256(json.dumps({k: v for k, v in event.items() if k != 'observed_at'}, sort_keys=True).encode()).hexdigest()
    receipt = args.artifacts / 'alert-delivered'
    if receipt.exists() and receipt.read_text() == key:
        return 0
    print('Trading trial exhausted a failure; operator attention required.', file=sys.stderr)
    if not os.access(args.hook, os.X_OK):
        print('External alert hook is not configured.', file=sys.stderr)
        return 1
    try:
        subprocess.run([str(args.hook)], input=json.dumps(event), text=True, check=True, timeout=10)
        atomic_write(receipt, key)
    except Exception:
        return 1
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
