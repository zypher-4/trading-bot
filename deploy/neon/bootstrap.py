"""Owner-only setup. Admin credentials enter via environment; runtime secret goes to GitHub stdin."""
import json
import os
from pathlib import Path
import secrets
import subprocess

import certifi
import psycopg
from psycopg import sql
from psycopg.conninfo import conninfo_to_dict, make_conninfo

REPOSITORY = 'zypher-4/trading-bot'


def bootstrap(admin_url, gh):
    params = conninfo_to_dict(admin_url)
    if not params.get('host','').endswith('.neon.tech') or params.get('user')=='paper_runner':
        raise ValueError('Dedicated Neon owner connection required')
    var = subprocess.run([gh,'api','repos/'+REPOSITORY+'/actions/variables/PAPER_TRIAL_ARMED'],
                         check=True,capture_output=True,text=True)
    if json.loads(var.stdout).get('value')!='false':
        raise ValueError('Repository must remain unarmed')
    password = secrets.token_urlsafe(36)
    with psycopg.connect(admin_url,sslmode='verify-full',sslrootcert=certifi.where(),connect_timeout=15) as db:
        db.execute((Path(__file__).parent/'schema.sql').read_text(),prepare=False)
        db.execute(sql.SQL('ALTER ROLE paper_runner PASSWORD {}').format(sql.Literal(password)))
    runtime = make_conninfo(admin_url,user='paper_runner',password=password,sslmode='verify-full')
    # Do not persist root CA paths from this machine: the adapter supplies certifi on each runner.
    clean = conninfo_to_dict(runtime)
    clean.pop('sslrootcert',None)
    runtime = make_conninfo(**clean)
    subprocess.run([gh,'secret','set','NEON_DATABASE_URL','--repo',REPOSITORY],
                   input=runtime,text=True,check=True,capture_output=True)
    return runtime


if __name__=='__main__':
    import argparse
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--gh',default='gh')
    args=parser.parse_args()
    try:
        bootstrap(os.environ['NEON_ADMIN_URL'],args.gh)
    except Exception:
        print('Private Neon setup failed; no credentials printed.')
        raise SystemExit(1)
    print('Limited Neon role configured; private Actions secret installed.')
