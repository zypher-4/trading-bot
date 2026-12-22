"""Run the entire suite with synthetic inputs, no ambient credentials, and temporary test data."""
import os
import socket
import sys
import tempfile

os.environ['PYTEST_DISABLE_PLUGIN_AUTOLOAD'] = '1'
sys.dont_write_bytecode = True
for name in ('ALPACA_API_KEY', 'ALPACA_SECRET_KEY', 'ALPACA_BASE_URL',
             'ALPACA_ACCOUNT_ID', 'ALPACA_SCORED_ACCOUNT_ID', 'VERIFY_ALPACA_API_KEY',
             'VERIFY_ALPACA_SECRET_KEY', 'VERIFY_ALPACA_ACCOUNT_ID', 'GITHUB_TOKEN',
             'HEALTHCHECKS_PING_URL', 'PAPER_TRIAL_ARMED', 'PAPER_TRIAL_START', 'NEON_DATABASE_URL',
             'NEON_API_KEY', 'NEON_ADMIN_URL'):
    os.environ.pop(name, None)


def deny(*args, **kwargs):
    raise AssertionError('Network access disabled by offline test runner')


socket.socket.connect = socket.socket.connect_ex = deny
socket.create_connection = socket.getaddrinfo = deny

import pytest
with tempfile.TemporaryDirectory(prefix='tradingbot-tests-') as temp:
    raise SystemExit(pytest.main(['-q', '-p', 'no:cacheprovider', '--basetemp', temp + '/pytest']
                                + (sys.argv[1:] or ['tests'])))
