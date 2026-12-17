import json
from unittest.mock import Mock, call

import pytest
from freezegun import freeze_time

from satellite.audit_logs import records
from satellite.ctx import ProxyContext
from satellite.proxy import ProxyMode
from satellite.routes import Operation, Phase
from satellite.transformers import manager
from satellite.vault.vault_handler import VaultFlows
from ..factories import RouteFactory, RuleEntryFactory, load_flow


def mock_transform(flow, *args, **kwargs):
    flow.transformed = True
    return True


@freeze_time()
def test_request_redact(monkeypatch):
    route = RouteFactory()
    rule_entry = RuleEntryFactory()

    monkeypatch.setattr(
        'satellite.vault.vault_handler.ctx.get_proxy_context',
        Mock(
            return_value=ProxyContext(
                mode=ProxyMode.FORWARD,
                port=9099,
            )
        ),
    )
    monkeypatch.setattr(
        'satellite.vault.vault_handler.match_route',
        Mock(return_value=(route, [rule_entry])),
    )
    monkeypatch.setattr(
        'satellite.vault.vault_handler.transform',
        mock_transform,
    )
    emit_audit_log_record = Mock()
    monkeypatch.setattr(
        'satellite.vault.vault_handler.audit_logs.emit',
        emit_audit_log_record,
    )

    flow = load_flow('http_raw')
    assert not hasattr(flow, 'request_raw')

    VaultFlows().request(flow)

    emit_audit_log_record.assert_called_once_with(
        records.VaultRequestAuditLogRecord(
            flow_id=flow.id,
            proxy_mode=ProxyMode.FORWARD,
            method=flow.request.method,
            uri=flow.request.url,
        ),
    )
    assert hasattr(flow, 'request_raw')
    assert flow.transformed
    assert flow.request.match_details == {
        'route_id': route.id,
        'filters': [{'id': rule_entry.id, 'operation_applied': True}],
    }


@freeze_time()
def test_response_redact(monkeypatch):
    route = RouteFactory()
    rule_entry = RuleEntryFactory()

    monkeypatch.setattr(
        'satellite.vault.vault_handler.ctx.get_proxy_context',
        Mock(
            return_value=ProxyContext(
                mode=ProxyMode.FORWARD,
                port=9099,
            )
        ),
    )
    monkeypatch.setattr(
        'satellite.vault.vault_handler.match_route',
        Mock(return_value=(route, [rule_entry])),
    )
    monkeypatch.setattr(
        'satellite.vault.vault_handler.transform',
        mock_transform,
    )
    emit_audit_log_record = Mock()
    monkeypatch.setattr(
        'satellite.vault.vault_handler.audit_logs.emit',
        emit_audit_log_record,
    )

    flow = load_flow('http_raw')
    flow.server_conn.wfile = Mock(get_log=Mock(return_value=b'abc'))
    flow.server_conn.rfile = Mock(get_log=Mock(return_value=b'qwerty'))
    assert not hasattr(flow, 'response_raw')

    VaultFlows().response(flow)

    emit_audit_log_record.assert_has_calls(
        [
            call(
                records.VaultTrafficLogRecord(
                    flow_id=flow.id,
                    proxy_mode=ProxyMode.FORWARD,
                    bytes=3,
                    label=records.TrafficLabel.TO_SERVER,
                )
            ),
            call(
                records.VaultTrafficLogRecord(
                    flow_id=flow.id,
                    proxy_mode=ProxyMode.FORWARD,
                    bytes=6,
                    label=records.TrafficLabel.FROM_SERVER,
                )
            ),
            call(
                records.UpstreamResponseLogRecord(
                    flow_id=flow.id,
                    proxy_mode=ProxyMode.FORWARD,
                    upstream='httpbin.org',
                    status_code=200,
                )
            ),
        ]
    )
    assert hasattr(flow, 'response_raw')
    assert flow.transformed
    assert flow.response.match_details == {
        'route_id': route.id,
        'filters': [{'id': rule_entry.id, 'operation_applied': True}],
    }


@freeze_time()
def test_operations(monkeypatch):
    route = RouteFactory()
    rule_entry = RuleEntryFactory(operations='"some json"')

    monkeypatch.setattr(
        'satellite.vault.vault_handler.ctx.get_proxy_context',
        Mock(
            return_value=ProxyContext(
                mode=ProxyMode.FORWARD,
                port=9099,
            )
        ),
    )
    monkeypatch.setattr(
        'satellite.vault.vault_handler.match_route',
        Mock(return_value=(route, [rule_entry])),
    )
    monkeypatch.setattr(
        'satellite.vault.vault_handler.transform',
        mock_transform,
    )
    monkeypatch.setattr('satellite.vault.vault_handler.audit_logs.emit', Mock())
    build_pipeline = Mock(return_value=Mock(evaluate=mock_transform))
    monkeypatch.setattr(
        'satellite.vault.vault_handler.build_pipeline',
        build_pipeline,
    )

    flow = load_flow('http_raw')
    assert not hasattr(flow, 'request_raw')

    VaultFlows().request(flow)

    assert flow.transformed
    assert flow.request.match_details == {
        'route_id': route.id,
        'filters': [{'id': rule_entry.id, 'operation_applied': True}],
    }


@pytest.mark.parametrize(
    'public, status, operation, applied',
    [
        (True, 401, Operation.ENRICH, False),
        (True, 500, Operation.ENRICH, False),
        (True, 399, Operation.ENRICH, True),
        (True, 401, Operation.REDACT, True),
        (False, 401, Operation.ENRICH, True),
    ],
)
def test_public_mode_reveals_nothing_in_error_responses(
    monkeypatch,
    public,
    status,
    operation,
    applied,
):
    route = RouteFactory()
    rule_entry = RuleEntryFactory(phase=Phase.RESPONSE, operation=operation)

    monkeypatch.setattr(
        'satellite.vault.vault_handler.ctx.get_proxy_context',
        Mock(return_value=ProxyContext(mode=ProxyMode.REVERSE, port=9098)),
    )
    monkeypatch.setattr(
        'satellite.vault.vault_handler.match_route',
        Mock(return_value=(route, [rule_entry])),
    )
    monkeypatch.setattr('satellite.vault.vault_handler.transform', mock_transform)
    monkeypatch.setattr('satellite.vault.vault_handler.audit_logs.emit', Mock())

    flow = load_flow('http_raw')
    flow.response.status_code = status

    VaultFlows(public=public).response(flow)

    assert getattr(flow, 'transformed', False) == applied


SSN = '123-45-6789'
OTHER_SSN = '987-65-4321'
REFUSED_REQUEST = {'errors': [{'message': 'Satellite could not tokenize this request'}]}
REFUSED_RESPONSE = {'errors': [{'message': 'Satellite could not reveal this response'}]}


@pytest.fixture
def route_to(monkeypatch):
    """Matches every flow to one route with the given entries."""
    monkeypatch.setattr(
        'satellite.vault.vault_handler.ctx.get_proxy_context',
        Mock(return_value=ProxyContext(mode=ProxyMode.REVERSE, port=9098)),
    )
    monkeypatch.setattr('satellite.vault.vault_handler.audit_logs.emit', Mock())

    def route_to(*entries):
        route = RouteFactory()
        for entry in entries:
            entry.rule_chain = route
        monkeypatch.setattr(
            'satellite.vault.vault_handler.match_route',
            Mock(return_value=(route, list(entries))),
        )

    return route_to


def _incoming_request(body):
    flow = load_flow('http_raw')
    flow.request.text = json.dumps(body)
    flow.response = None  # Not sent upstream yet.
    return flow


def _upstream_response(body):
    flow = load_flow('http_raw')
    flow.response.text = json.dumps(body)
    return flow


def _assert_refused(flow, body):
    assert flow.response.status_code == 502
    assert flow.response.headers['Content-Type'] == 'application/json'
    assert json.loads(flow.response.content) == body


def test_request_with_a_value_is_forwarded_with_a_token(route_to):
    route_to(RuleEntryFactory(transformer_config=['$.redact_ssn']))
    flow = _incoming_request({'redact_ssn': SSN, 'name': 'Ann'})

    VaultFlows().request(flow)

    assert flow.response is None
    body = json.loads(flow.request.content)
    assert body['redact_ssn'].startswith('tok_')
    assert body['name'] == 'Ann'


def test_request_that_fails_to_tokenize_is_refused(route_to, caplog):
    route_to(RuleEntryFactory(transformer_config=['$.redact_ssn']))
    flow = _incoming_request({'redact_ssn': [SSN]})

    VaultFlows().request(flow)

    # mitmproxy sends a response set in the request hook to the client
    # instead of sending the request upstream, then calls the response hook.
    _assert_refused(flow, REFUSED_REQUEST)
    VaultFlows().response(flow)
    _assert_refused(flow, REFUSED_REQUEST)

    assert 'Satellite could not process the request of flow' in caplog.text
    assert 'Traceback' in caplog.text
    assert SSN not in caplog.text


def test_request_is_refused_when_a_later_value_fails(route_to, caplog, monkeypatch):
    real_redact = manager.redact

    def redact(value, *args, **kwargs):
        if value == OTHER_SSN:
            raise RuntimeError(f'Cannot store {value}')
        return real_redact(value, *args, **kwargs)

    monkeypatch.setattr('satellite.transformers.manager.redact', redact)
    route_to(
        RuleEntryFactory(transformer_config=['$.first']),
        RuleEntryFactory(transformer_config=['$.ssn', '$.second']),
    )
    flow = _incoming_request({'first': 'abc', 'ssn': SSN, 'second': OTHER_SSN})

    VaultFlows().request(flow)

    _assert_refused(flow, REFUSED_REQUEST)
    assert 'RuntimeError' in caplog.text
    assert OTHER_SSN not in caplog.text


def test_response_that_fails_to_reveal_is_replaced(route_to, caplog, monkeypatch):
    def reveal(alias, *args, **kwargs):
        raise RuntimeError(f'Cannot read {alias}')

    monkeypatch.setattr('satellite.transformers.manager.reveal', reveal)
    route_to(
        RuleEntryFactory(
            phase=Phase.RESPONSE,
            operation=Operation.ENRICH,
            transformer_config=['$.ssn'],
        )
    )
    flow = _upstream_response({'ssn': 'tok_sandbox_abc', 'name': 'Ann'})

    VaultFlows().response(flow)

    _assert_refused(flow, REFUSED_RESPONSE)
    assert 'Satellite could not process the response of flow' in caplog.text
    assert 'tok_sandbox_abc' not in caplog.text


def test_response_with_an_unknown_alias_passes_through(route_to):
    route_to(
        RuleEntryFactory(
            phase=Phase.RESPONSE,
            operation=Operation.ENRICH,
            transformer_config=['$.ssn'],
        )
    )
    upstream_body = {'ssn': 'tok_sandbox_unknown', 'name': 'Ann'}
    flow = _upstream_response(upstream_body)

    VaultFlows().response(flow)

    assert flow.response.status_code == 200
    assert json.loads(flow.response.content) == upstream_body
