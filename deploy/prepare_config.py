"""Generate the host configuration without modifying the checked-in dry-run default."""
import argparse
from datetime import date
from pathlib import Path
import yaml

from tradingbot.config import AppConfig

parser = argparse.ArgumentParser(description=__doc__)
parser.add_argument('--start', required=True, type=date.fromisoformat)
parser.add_argument('--output', required=True, type=Path)
args = parser.parse_args()
raw = yaml.safe_load(Path('config.yaml').read_text())
raw['execution']['dry_run'] = False
raw['trial'].update(armed=True, name='paper-trial', start=args.start.isoformat())
raw['logging'].update(db_path='/var/lib/tradingbot/trial.sqlite', level='WARNING')
AppConfig.model_validate(raw)
with args.output.open('x') as stream:
    yaml.safe_dump(raw, stream, sort_keys=False)
