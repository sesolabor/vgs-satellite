import json
from unittest.mock import Mock, call

import pytest
from freezegun import freeze_time
from sqlalchemy.exc import OperationalError

from satellite import audit_logs
from satellite.aliases import AliasGeneratorType
from satellite.audit_logs import records
from satellite.ctx import ProxyContext
from satellite.operations.operations import CustomScriptOperation
from satellite.proxy import ProxyMode
from satellite.routes import Operation, Phase
from satellite.transformers import TransformerType, manager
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


def test_request_that_fails_to_tokenize_is_refused(route_to, caplog, monkeypatch):
    route_to(RuleEntryFactory(transformer_config=['$.redact_ssn']))
    flow = _incoming_request({'redact_ssn': [SSN]})

    VaultFlows().request(flow)

    _assert_refused(flow, REFUSED_REQUEST)
    assert flow.response_raw.content == flow.response.content

    # mitmproxy sends a response set in the request hook to the client
    # instead of sending the request upstream, then calls the response hook.
    # That hook leaves the refusal alone, even if it would fail itself.
    monkeypatch.setattr(
        'satellite.vault.vault_handler.match_route',
        Mock(side_effect=_database_down()),
    )
    VaultFlows().response(flow)
    _assert_refused(flow, REFUSED_REQUEST)
    assert not any(
        isinstance(args[0], records.UpstreamResponseLogRecord)
        for args, _ in audit_logs.emit.call_args_list
    )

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


def test_request_with_an_empty_body_is_forwarded(route_to):
    route_to(RuleEntryFactory(transformer_config=['$.redact_ssn']))
    flow = _incoming_request({})
    flow.request.content = b''

    VaultFlows().request(flow)

    assert flow.response is None
    assert flow.request.content == b''


def test_response_with_an_empty_body_passes_through(route_to):
    route_to(
        RuleEntryFactory(
            phase=Phase.RESPONSE,
            operation=Operation.ENRICH,
            transformer_config=['$.ssn'],
        )
    )
    flow = _upstream_response({})
    upstream = flow.response
    upstream.status_code = 204
    upstream.content = b''

    VaultFlows().response(flow)

    assert flow.response is upstream
    assert flow.response.status_code == 204
    assert flow.response.content == b''


def test_request_with_a_whitespace_only_body_is_refused(route_to):
    route_to(RuleEntryFactory(transformer_config=['$.ssn']))
    flow = _incoming_request({})
    flow.request.content = b' \n'

    VaultFlows().request(flow)

    _assert_refused(flow, REFUSED_REQUEST)


JSON_SSN = (TransformerType.JSON_PATH, '$.ssn')
XML_SSN = (TransformerType.XPATH, '//ssn')


@pytest.mark.parametrize(
    'transformer_and_path, status, body, error',
    [
        (JSON_SSN, 404, b'<html>Not found</html>', 'JSONDecodeError'),
        (JSON_SSN, 302, b'Found. Redirecting', 'JSONDecodeError'),
        (JSON_SSN, 200, b'{"ssn": "tok_sandbox_abc', 'JSONDecodeError'),
        (JSON_SSN, 200, b' \n', 'JSONDecodeError'),
        (JSON_SSN, 200, b'\xff\xd8 tok_sandbox_abc', 'UnicodeDecodeError'),
        (XML_SSN, 404, b'Not found', 'XMLSyntaxError'),
    ],
)
def test_response_that_cannot_be_parsed_passes_through(
    route_to,
    caplog,
    transformer_and_path,
    status,
    body,
    error,
):
    transformer, path = transformer_and_path
    entry = RuleEntryFactory(
        phase=Phase.RESPONSE,
        operation=Operation.ENRICH,
        transformer=transformer,
        transformer_config=[path],
    )
    route_to(entry)
    flow = _upstream_response({})
    upstream = flow.response
    upstream.status_code = status
    upstream.content = body

    VaultFlows().response(flow)

    assert flow.response is upstream
    assert flow.response.status_code == status
    assert flow.response.content == body
    [warning] = [r for r in caplog.records if r.levelname == 'WARNING']
    assert entry.id in warning.message
    assert entry.rule_chain.id in warning.message
    assert warning.message.endswith(f': {error}')
    assert body.decode(errors='ignore') not in caplog.text


def test_request_that_cannot_be_parsed_is_refused(route_to):
    route_to(RuleEntryFactory(transformer_config=['$.redact_ssn']))
    flow = _incoming_request({})
    flow.request.content = f'{{"redact_ssn": "{SSN}'.encode()

    VaultFlows().request(flow)

    _assert_refused(flow, REFUSED_REQUEST)


def _database_down():
    return OperationalError('SELECT', {}, Exception('connection lost'))


@pytest.mark.parametrize(
    'phase, make_flow, refused',
    [
        (Phase.REQUEST, _incoming_request, REFUSED_REQUEST),
        (Phase.RESPONSE, _upstream_response, REFUSED_RESPONSE),
    ],
)
def test_flow_is_refused_when_the_route_lookup_fails(
    route_to,
    monkeypatch,
    phase,
    make_flow,
    refused,
):
    route_to()
    monkeypatch.setattr(
        'satellite.vault.vault_handler.match_route',
        Mock(side_effect=_database_down()),
    )
    flow = make_flow({'redact_ssn': SSN})

    getattr(VaultFlows(), phase.value.lower())(flow)

    _assert_refused(flow, refused)


def test_request_is_refused_when_saving_the_alias_fails(
    route_to,
    caplog,
    monkeypatch,
):
    def save(self, alias):
        try:
            raise ValueError(f'Cannot store {alias.value}')
        except ValueError:
            # As when the rollback after the failed save also fails.
            raise _database_down()

    monkeypatch.setattr('satellite.aliases.store.AliasStore.save', save)
    route_to(RuleEntryFactory(transformer_config=['$.redact_ssn']))
    # No NUL character in the value: on Postgres it would already fail the
    # alias lookup, so the save under test would never run.
    flow = _incoming_request({'redact_ssn': OTHER_SSN})

    VaultFlows().request(flow)

    _assert_refused(flow, REFUSED_REQUEST)
    assert 'OperationalError' in caplog.text
    assert 'Raised while handling: ValueError' in caplog.text
    assert OTHER_SSN not in caplog.text
    assert 'connection lost' not in caplog.text  # No messages at all.


def test_request_with_a_null_value_is_forwarded(route_to):
    route_to(
        RuleEntryFactory(
            transformer_config=['$.card_number'],
            public_token_generator=AliasGeneratorType.FPE_SIX_T_FOUR,
        )
    )
    body = {'card_number': None, 'name': 'Ann'}
    flow = _incoming_request(body)

    VaultFlows().request(flow)

    assert flow.response is None
    assert json.loads(flow.request.content) == body


@pytest.mark.parametrize(
    'phase, make_flow',
    [(Phase.REQUEST, _incoming_request), (Phase.RESPONSE, _upstream_response)],
)
def test_refusal_of_a_head_request_has_no_body(
    route_to,
    monkeypatch,
    phase,
    make_flow,
):
    route_to()
    monkeypatch.setattr(
        'satellite.vault.vault_handler.match_route',
        Mock(side_effect=_database_down()),
    )
    flow = make_flow({})
    flow.request.method = 'HEAD'

    getattr(VaultFlows(), phase.value.lower())(flow)

    assert flow.response.status_code == 502
    assert flow.response.content == b''


def test_request_is_refused_when_an_operation_fails(route_to, caplog, monkeypatch):
    def evaluate(code, message):
        raise RuntimeError(f'Cannot process {message.data}')

    monkeypatch.setattr('satellite.operations.operations.evaluate', evaluate)
    monkeypatch.setattr(
        'satellite.operations.operations.get_proxy_context',
        Mock(return_value=ProxyContext(mode=ProxyMode.REVERSE, port=9098)),
    )
    route_to(
        RuleEntryFactory(
            operations=[
                {
                    'name': CustomScriptOperation.operation_name,
                    'parameters': {'script': 'request'},
                }
            ],
        )
    )
    flow = _incoming_request({'redact_ssn': SSN})

    VaultFlows().request(flow)

    _assert_refused(flow, REFUSED_REQUEST)
    assert 'RuntimeError' in caplog.text
    assert SSN not in caplog.text


def test_request_is_refused_when_logging_fails(route_to, monkeypatch):
    route_to()
    monkeypatch.setattr(
        'satellite.vault.vault_handler.match_route',
        Mock(side_effect=_database_down()),
    )
    monkeypatch.setattr(
        'satellite.vault.vault_handler.logger.error',
        Mock(side_effect=ValueError('Queue is closed')),
    )
    flow = _incoming_request({'redact_ssn': SSN})

    with pytest.raises(ValueError):
        VaultFlows().request(flow)

    _assert_refused(flow, REFUSED_REQUEST)


def test_replay_of_a_refused_flow_is_processed_as_new(route_to, monkeypatch):
    route_to()
    monkeypatch.setattr(
        'satellite.vault.vault_handler.match_route',
        Mock(side_effect=_database_down()),
    )
    flow = _incoming_request({'redact_ssn': SSN})
    VaultFlows().request(flow)
    _assert_refused(flow, REFUSED_REQUEST)

    # mitmproxy's replay clears the response but keeps the metadata.
    flow.response = None
    route_to(RuleEntryFactory(transformer_config=['$.redact_ssn']))
    VaultFlows().request(flow)
    assert flow.response is None
    assert json.loads(flow.request.content)['redact_ssn'].startswith('tok_')

    upstream = _upstream_response({'ok': True}).response
    flow.response = upstream
    VaultFlows().response(flow)
    assert flow.response is upstream
    assert flow.response_raw.content == upstream.content


@pytest.mark.parametrize('phase', [Phase.REQUEST, Phase.RESPONSE])
@pytest.mark.parametrize(
    'codings, content_length, expected',
    [
        ('chunked', '4', (None, '14')),
        ('Chunked', '4', (None, '14')),
        ('chunked', None, ('chunked', None)),
        ('gzip, chunked', '14', ('gzip, chunked', None)),
        (None, '14', (None, '14')),
    ],
)
def test_message_has_one_body_length(
    route_to, monkeypatch, phase, codings, content_length, expected
):
    route_to(RuleEntryFactory(phase=phase))
    monkeypatch.setattr(
        'satellite.vault.vault_handler.transform', Mock(return_value=False)
    )
    flow = load_flow('http_raw')
    flow.server_conn.wfile = Mock(get_log=Mock(return_value=b''))
    flow.server_conn.rfile = Mock(get_log=Mock(return_value=b''))
    message = flow.request if phase == Phase.REQUEST else flow.response
    message.raw_content = b'{"foo": "bar"}'
    for name, value in [
        ('Transfer-Encoding', codings),
        ('Content-Length', content_length),
    ]:
        message.headers.pop(name, None)
        if value:
            message.headers[name] = value

    getattr(VaultFlows(), phase.value.lower())(flow)

    headers = message.headers
    assert (
        headers.get('Transfer-Encoding'),
        headers.get('Content-Length'),
    ) == expected
    assert message.raw_content == b'{"foo": "bar"}'
