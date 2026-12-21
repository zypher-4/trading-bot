"""Pinned SDK transport, authentication, execution mapping, and account activity contracts."""
from datetime import datetime, timedelta
from types import SimpleNamespace

from alpaca.common.exceptions import APIError
from requests import HTTPError
import pytest

from tradingbot.broker import (AlpacaBroker, BrokerSafetyError, DefinitiveRejection,
                               TransientRejection, UnknownSubmission)
from tradingbot.config import BrokerConfig
from tradingbot.portfolio import Order
from tradingbot.sessions import NY
from tests.test_broker import secrets


def api_error(status):
    response = SimpleNamespace(status_code=status)
    return APIError('{"code": 1, "message": "synthetic sensitive text"}', HTTPError(response=response))


class Client:
    def __init__(self, *a, **kw):
        self.requests = []
        self.status = 'filled'

    def get_account(self):
        return SimpleNamespace(id='synthetic', status='ACTIVE', trading_blocked=False, account_blocked=False)

    def submit_order(self, request):
        self.requests.append(request)
        if isinstance(self.status, Exception):
            raise self.status
        return SimpleNamespace(id='test-order', client_order_id=request.client_order_id,
                               status=self.status, filled_qty='2.5', filled_avg_price='100.25')

    def get_order_by_client_id(self, cid):
        if isinstance(self.status, Exception):
            raise self.status
        return SimpleNamespace(id='test-order', client_order_id=cid, status=self.status,
                               filled_qty='2.5', filled_avg_price='100.25')


@pytest.fixture
def broker():
    return AlpacaBroker(BrokerConfig(), secrets(), client_factory=Client)


def test_authentication_never_returns_raw_identifier(broker):
    scope = broker.authenticate('synthetic')
    assert len(scope) == 64 and 'synthetic' not in scope
    with pytest.raises(BrokerSafetyError, match='binding'):
        broker.authenticate('wrong')


def test_binding_checks_account_block_and_status(broker):
    broker._client.get_account = lambda: SimpleNamespace(id='synthetic', status='ACTIVE',
                                                        trading_blocked=True, account_blocked=False)
    with pytest.raises(BrokerSafetyError):
        broker.authenticate('synthetic')


def test_client_id_and_actual_fill_fields_roundtrip(broker):
    result = broker.submit_intent(Order('SPY', 'buy', 250, 0, .1), 'stable-id')
    assert broker._client.requests[0].client_order_id == 'stable-id'
    assert result.filled_qty == '2.5' and result.filled_avg_price == '100.25'
    assert broker.lookup_order('stable-id') == result


@pytest.mark.parametrize('status, exception', [(429, TransientRejection), (422, DefinitiveRejection),
                                               (504, UnknownSubmission), (500, UnknownSubmission)])
def test_http_outcome_classification_sanitizes_errors(broker, status, exception):
    broker._client.status = api_error(status)
    with pytest.raises(exception) as error:
        broker.submit_intent(Order('SPY', 'buy', 100, 0, .1), 'stable')
    assert 'sensitive' not in str(error.value)


def test_only_lookup_404_is_missing(broker):
    broker._client.status = api_error(404)
    assert broker.lookup_order('missing') is None
    broker._client.status = api_error(500)
    with pytest.raises(RuntimeError):
        broker.lookup_order('unavailable')


def test_pinned_sdk_never_automatically_reposts_and_has_timeout(monkeypatch):
    import requests
    calls = []
    def request(self, method, url, **kw):
        calls.append((method, kw))
        response = requests.Response()
        response.status_code = 504
        response._content = b'{"message":"synthetic"}'
        return response
    monkeypatch.setattr(requests.Session, 'request', request)
    real_sdk = AlpacaBroker(BrokerConfig(), secrets())
    with pytest.raises(UnknownSubmission):
        real_sdk.submit_intent(Order('SPY', 'buy', 100, 0, .1), 'stable-id')
    assert len(calls) == 1
    assert calls[0][0].upper() == 'POST'
    assert calls[0][1]['timeout'] == (5., 15.)
    assert calls[0][1]['json']['client_order_id'] == 'stable-id'


def test_broker_clock_must_be_current_and_open(broker):
    now = datetime(2025, 3, 12, 9, 45, tzinfo=NY)
    broker._client.get_clock = lambda: SimpleNamespace(is_open=True, timestamp=now)
    assert broker.regular_session_open(now)
    assert not broker.regular_session_open(now + timedelta(minutes=10))


def test_activity_pagination_and_no_private_metadata(broker):
    start = datetime(2025, 3, 12, 9, 45, tzinfo=NY)
    first = [{'activity_type': 'FILL', 'id': f'fake-{i}'} for i in range(100)]
    second = [{'activity_type': 'CSD', 'net_amount': '500', 'transaction_time':
               (start + timedelta(days=1)).isoformat(), 'id': 'private-metadata'}]
    calls = []
    def get(path, params):
        calls.append(params)
        return first if len(calls) == 1 else second
    broker._client.get = get
    flows = broker.cash_flows(start, start + timedelta(days=5))
    assert flows[0]['amount'] == '500'
    assert 'private-metadata' not in str(flows)
    assert calls[1]['page_token'] == 'fake-99'


def test_date_only_interior_cash_flow_is_supported_but_boundary_is_flagged(broker):
    start = datetime(2025, 3, 12, 9, 45, tzinfo=NY)
    page = [{'activity_type': 'CSD', 'net_amount': '100', 'date': '2025-03-13'}]
    broker._client.get = lambda *_: page
    assert broker.cash_flows(start, start + timedelta(days=5))[0]['amount'] == '100'
    page[0]['date'] = '2025-03-12'
    with pytest.raises(RuntimeError, match='Boundary'):
        broker.cash_flows(start, start + timedelta(days=5))
