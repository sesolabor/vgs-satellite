import base64
import http.client
import json
import os
import socket
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock

import pytest
from tornado import gen
from tornado.httpclient import AsyncHTTPClient, HTTPClient
from tornado.httputil import HTTPHeaders
from tornado.testing import AsyncHTTPTestCase
from tornado.web import Application, RequestHandler

from satellite.config import SatelliteConfig
from satellite.tests.controller.test_route_handlers import CREATE_ROUTE_REQUEST
from satellite.web_application import (
    MAX_RESPONSE_SIZE,
    PublicApplication,
    QuietErrorsMixin,
)


APP_PATH = Path(__file__).parents[2] / 'app.py'
USERNAME = 'satellite-user'
PASSWORD = 'correct-horse-battery'
SSN = '123-45-6789'
MAX_REQUEST_SIZE = SatelliteConfig().max_request_size
ALL_INTERFACES = {'00000000', '00000000000000000000000000000000'}
LOOPBACK = '0100007F'

ROUTES_YAML = """data:
- attributes:
    destination_override_endpoint: 'http://unused.invalid'
    entries:
{entries}
    host_endpoint: '.*'
    protocol: http
    source_endpoint: '*'
    tags: {{}}
    transport: HTTP
  id: 3f0b6c1e-6a52-4d0f-9d55-2f6f0d4b7a10
  type: rule_chain
version: 1
"""

ROUTE_ENTRY = """    - classifiers: {{}}
      config:
        condition: AND
        rules:
        - expression:
            field: PathInfo
            operator: equals
            type: string
            values: ['{path}']
      id_selector: null
      operation: {operation}
      operations: null
      phase: {phase}
      public_token_generator: UUID
      targets: [body]
      token_manager: PERSISTENT
      transformer: JSON_PATH
      transformer_config: ['$.ssn']
"""


class FakeUpstream(BaseHTTPRequestHandler):
    """
    Echoes the request body, with the status asked for in X-Answer. With
    X-Chunked, it sends the body in chunks and no Content-Length.
    """

    protocol_version = 'HTTP/1.1'  # Chunks need it.

    received_bodies = []
    received_headers = []
    received_paths = []

    def do_GET(self):
        self.received_headers.append(self.headers)
        self.received_paths.append(self.path)
        self._respond(200, b'hello')

    def _answer_with_method(self):
        self._respond(207, self.command.encode())

    do_FINISH = do_FLUSH = do_PROPFIND = do_WRITE = _answer_with_method

    def do_POST(self):
        body = self.rfile.read(int(self.headers['Content-Length']))
        self.received_bodies.append(body)
        self._respond(int(self.headers.get('X-Answer', 201)), body)

    def _respond(self, status: int, body: bytes):
        self.send_response(status)
        self.send_header('Content-Type', 'application/json')
        chunked = 'X-Chunked' in self.headers
        if chunked:
            self.send_header('Transfer-Encoding', 'chunked')
            half = len(body) // 2
            chunks = [body[:half], body[half:], b'']
            body = b''.join(b'%x\r\n%s\r\n' % (len(c), c) for c in chunks)
        else:
            self.send_header('Content-Length', str(len(body)))
        self.send_header('X-Upstream', 'fake')
        self.send_header('X-Tab', 'a\tb')
        self.send_header('Set-Cookie', 'first=1; Path=/')
        self.send_header('Set-Cookie', 'second=2; Path=/')
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(('127.0.0.1', 0))
        return sock.getsockname()[1]


def _run_satellite(tmp_path: Path, **env) -> subprocess.Popen:
    log = open(tmp_path / 'satellite.log', 'wb')
    return subprocess.Popen(
        [sys.executable, str(APP_PATH)],
        env={
            **{
                name: value
                for name, value in os.environ.items()
                if not name.startswith('SATELLITE_')
            },
            'SATELLITE_DIR': str(tmp_path),
            'SATELLITE_DB_PATH': str(tmp_path / 'db.sqlite'),
            **env,
        },
        stdout=log,
        stderr=subprocess.STDOUT,
    )


def _wait_until_started(proc, client, public_port: int, tmp_path: Path):
    deadline = time.monotonic() + 30
    while True:
        try:
            client.fetch(f'http://127.0.0.1:{public_port}/healthz')
            return
        except ConnectionRefusedError:
            pass
        assert proc.poll() is None, (tmp_path / 'satellite.log').read_text()
        assert time.monotonic() < deadline, 'Satellite did not start.'
        time.sleep(0.5)


@pytest.fixture(scope='module')
def satellite(tmp_path_factory):
    tmp_path = tmp_path_factory.mktemp('public-mode')

    upstream = ThreadingHTTPServer(('127.0.0.1', 0), FakeUpstream)
    threading.Thread(target=upstream.serve_forever, daemon=True).start()

    entries = ''.join(
        ROUTE_ENTRY.format(path=path, operation=operation, phase=phase)
        for path, operation, phase in [
            ('/api/save', 'REDACT', 'REQUEST'),
            ('/api/reveal', 'ENRICH', 'REQUEST'),
            ('/api/show', 'ENRICH', 'RESPONSE'),
        ]
    )
    routes_path = tmp_path / 'routes.yml'
    routes_path.write_text(ROUTES_YAML.format(entries=entries))

    ports = {
        'public': _free_port(),
        'api': _free_port(),
        'reverse': _free_port(),
        'forward': _free_port(),
    }
    proc = _run_satellite(
        tmp_path,
        SATELLITE_PUBLIC_PORT=str(ports['public']),
        SATELLITE_API_PORT=str(ports['api']),
        SATELLITE_REVERSE_PROXY_PORT=str(ports['reverse']),
        SATELLITE_FORWARD_PROXY_PORT=str(ports['forward']),
        SATELLITE_API_USERNAME=USERNAME,
        SATELLITE_API_PASSWORD=PASSWORD,
        SATELLITE_ROUTES_PATH=str(routes_path),
        SATELLITE_UPSTREAM_URL=f'http://127.0.0.1:{upstream.server_port}',
    )
    client = HTTPClient()
    try:
        _wait_until_started(proc, client, ports['public'], tmp_path)
        yield {
            'client': client,
            'log_path': tmp_path / 'satellite.log',
            'ports': ports,
            'url': f'http://127.0.0.1:{ports["public"]}',
        }
    finally:
        client.close()
        proc.terminate()
        proc.wait(10)
        upstream.shutdown()


def _fetch(satellite, path, auth=None, **kwargs):
    headers = kwargs.pop('headers', {})
    if auth:
        encoded = base64.b64encode(':'.join(auth).encode()).decode()
        headers['Authorization'] = f'Basic {encoded}'
    return satellite['client'].fetch(
        satellite['url'] + path,
        headers=headers,
        raise_error=False,
        **kwargs,
    )


def _post_json(satellite, path, data, **kwargs):
    return _fetch(
        satellite,
        path,
        method='POST',
        body=json.dumps(data),
        headers={'Content-Type': 'application/json', **kwargs.pop('headers', {})},
        **kwargs,
    )


AUTHS = {
    'no password': None,
    'wrong password': (USERNAME, 'wrong'),
    'wrong username': ('wrong', PASSWORD),
    'right password': (USERNAME, PASSWORD),
}


@pytest.mark.parametrize('auth', AUTHS.values(), ids=AUTHS.keys())
def test_aliases_need_the_password(satellite, auth):
    authorized = auth == (USERNAME, PASSWORD)

    response = _post_json(
        satellite,
        '/aliases',
        {'data': [{'value': SSN, 'format': 'UUID'}]},
        auth=auth,
    )
    if not authorized:
        assert response.code == 401
        assert response.headers['WWW-Authenticate'] == 'Basic realm="Satellite"'
        assert SSN not in response.body.decode()
        for path in ['/aliases?q=tok_unknown', '/aliases/tok_unknown']:
            assert _fetch(satellite, path, auth=auth).code == 401
        return

    assert response.code == 200
    alias = json.loads(response.body)['data'][0]['aliases'][0]['alias']
    for path in [f'/aliases?q={alias}', f'/aliases/{alias}']:
        response = _fetch(satellite, path, auth=auth)
        assert response.code == 200
        assert SSN in response.body.decode()


@pytest.mark.parametrize('auth', AUTHS.values(), ids=AUTHS.keys())
def test_health_and_proxy_need_no_password(satellite, auth):
    for method in ['GET', 'HEAD']:
        response = _fetch(satellite, '/healthz', auth=auth, method=method)
        assert response.code == 200
        assert response.body == b''
    response = _post_json(satellite, '/api/save', {'ssn': SSN}, auth=auth)
    assert response.code == 201


def test_basic_auth_allows_several_spaces(satellite):
    encoded = base64.b64encode(f'{USERNAME}:{PASSWORD}'.encode()).decode()
    response = _fetch(
        satellite,
        '/aliases?q=tok_unknown',
        headers={'Authorization': f'Basic   {encoded}'},
    )
    assert response.code == 200


@pytest.mark.parametrize('auth', AUTHS.values(), ids=AUTHS.keys())
@pytest.mark.parametrize(
    'path',
    [
        '/',
        '/api',
        '/flows',
        '/flows.json',
        '/logs/1',
        '/route',
        '/updates',
        '/spec.json',
        '/spec.yaml',
        '/apidocs/',
    ],
)
def test_other_paths_are_not_found(satellite, path, auth):
    assert _fetch(satellite, path, auth=auth).code == 404


def test_save_and_reveal_through_the_proxy(satellite):
    FakeUpstream.received_bodies.clear()

    response = _post_json(satellite, '/api/save', {'ssn': SSN, 'name': 'Ann'})

    assert response.code == 201
    assert response.headers['X-Upstream'] == 'fake'
    assert response.headers.get_list('Set-Cookie') == [
        'first=1; Path=/',
        'second=2; Path=/',
    ]
    token = json.loads(response.body)['ssn']
    assert token != SSN
    assert SSN.encode() not in FakeUpstream.received_bodies[-1]

    response = _post_json(satellite, '/api/reveal', {'ssn': token})
    assert response.code == 201
    assert json.loads(response.body) == {'ssn': SSN}


def test_reveal_in_a_chunked_response(satellite):
    token = json.loads(_post_json(satellite, '/api/save', {'ssn': SSN}).body)['ssn']

    response = _post_json(
        satellite, '/api/show', {'ssn': token}, headers={'X-Chunked': '1'}
    )

    assert response.code == 201
    assert json.loads(response.body) == {'ssn': SSN}
    assert response.headers['X-Upstream'] == 'fake'


def test_chunked_response_with_nothing_to_reveal(satellite):
    data = {'name': 'Ann'}
    response = _post_json(satellite, '/api/show', data, headers={'X-Chunked': '1'})
    assert response.code == 201
    assert json.loads(response.body) == data


def test_chunked_request_with_a_wrong_content_length_stays_one_request(satellite):
    FakeUpstream.received_bodies.clear()
    body = b'{"name": "Ann", "note": "nothing to tokenize"}'

    # Straight to the reverse proxy: the public port refuses such a request.
    port = satellite['ports']['reverse']
    with socket.create_connection(('127.0.0.1', port), timeout=10) as sock:
        sock.sendall(
            b'POST /api/save HTTP/1.1\r\nHost: localhost\r\n'
            b'Content-Type: application/json\r\nContent-Length: 4\r\n'
            b'Transfer-Encoding: chunked\r\n\r\n'
            b'%x\r\n%s\r\n0\r\n\r\n' % (len(body), body)
        )
        response = http.client.HTTPResponse(sock)
        response.begin()
        assert response.status == 201
        assert response.read() == body

    assert FakeUpstream.received_bodies == [body]


def test_request_that_fails_to_tokenize_never_reaches_the_upstream(satellite):
    FakeUpstream.received_bodies.clear()

    # The route expects a string, and a list cannot be stored as one value.
    response = _post_json(satellite, '/api/save', {'ssn': [SSN]})

    assert response.code == 502
    assert response.headers['Content-Type'] == 'application/json'
    assert json.loads(response.body) == {
        'errors': [{'message': 'Satellite could not tokenize this request'}]
    }
    assert FakeUpstream.received_bodies == []
    log = satellite['log_path'].read_text()
    assert 'Satellite could not process the request' in log
    assert SSN not in log


@pytest.mark.parametrize('status', [201, 401, 500])
def test_upstream_errors_reveal_nothing(satellite, status):
    response = _post_json(satellite, '/api/save', {'ssn': SSN})
    token = json.loads(response.body)['ssn']

    # The route reveals the SSN in the response, and the upstream echoes the
    # request, so a reveal on an error would give the value to anyone.
    response = _post_json(
        satellite,
        '/api/show',
        {'ssn': token},
        headers={'X-Answer': str(status)},
    )

    assert response.code == status
    assert json.loads(response.body) == {'ssn': SSN if status < 400 else token}


def test_proxy_passes_responses_unchanged(satellite):
    response = _fetch(satellite, '/api/get')
    assert response.code == 200
    assert response.body == b'hello'
    assert response.headers['X-Tab'] == 'a b'
    assert 'Etag' not in response.headers

    # Satellite adds no ETag of its own, so it never turns a 200 into a 304.
    response = _fetch(satellite, '/api/get', headers={'If-None-Match': '*'})
    assert response.code == 200
    assert response.body == b'hello'

    # Including methods named like Tornado's own handler methods.
    for method in ['PROPFIND', 'FLUSH', 'FINISH', 'WRITE']:
        response = _fetch(
            satellite,
            '/api/get',
            method=method,
            allow_nonstandard_methods=True,
        )
        assert response.code == 207
        assert response.body == method.encode()

    error = {'error': 'upstream timeout'}
    response = _post_json(satellite, '/api/save', error, headers={'X-Answer': '599'})
    assert response.code == 599
    assert json.loads(response.body) == error


def test_proxy_passes_repeated_headers_in_order(satellite):
    headers = HTTPHeaders()
    for name, value in [
        ('Cookie', 'session=1'),
        ('X-Tag', 'first'),
        ('Cookie', 'theme=dark'),
        ('X-Tag', 'second'),
    ]:
        headers.add(name, value)

    response = _fetch(satellite, '/api/get', headers=headers)

    assert response.code == 200
    received = FakeUpstream.received_headers[-1]
    assert received.get_all('Cookie') == ['session=1', 'theme=dark']
    assert received.get_all('X-Tag') == ['first', 'second']


def test_large_body_through_the_proxy(satellite):
    padding = 'x' * 5_000_000
    # Clients such as curl ask the server to confirm before a large body.
    response = _post_json(
        satellite,
        '/api/save',
        {'ssn': SSN, 'padding': padding},
        expect_100_continue=True,
    )
    assert response.code == 201
    body = json.loads(response.body)
    assert body['padding'] == padding
    assert body['ssn'] != SSN


@pytest.mark.parametrize(
    'header, size',
    [(b'\x89PNG\r\n\x1a\n', 1024 * 1024), (b'%PDF-1.7\n', 10 * 1024 * 1024)],
    ids=['image', '10 MB PDF'],
)
def test_save_and_reveal_a_document(satellite, header, size):
    # A document travels as base64, a third larger than the file.
    document = base64.b64encode(header + os.urandom(size)).decode()

    response = _post_json(
        satellite, '/api/save', {'ssn': document}, expect_100_continue=True
    )
    assert response.code == 201
    token = json.loads(response.body)['ssn']
    assert token != document

    response = _post_json(satellite, '/api/reveal', {'ssn': token})
    assert response.code == 201
    assert json.loads(response.body) == {'ssn': document}


def test_nothing_is_kept_or_logged(satellite):
    for _ in range(3):
        _post_json(satellite, '/api/save', {'ssn': SSN})
    _post_json(satellite, f'/api/save?ssn={SSN}', {})
    _post_json(
        satellite,
        '/aliases',
        {'data': [{'value': SSN, 'format': 'UUID'}]},
        auth=(USERNAME, PASSWORD),
    )
    # Requests that fail, with a value where a token or nothing belongs.
    _post_json(satellite, '/api/reveal', {'ssn': SSN})
    _fetch(satellite, f'/flows?ssn={SSN}')
    _fetch(satellite, f'/aliases?ssn={SSN}', auth=(USERNAME, PASSWORD))
    _fetch(satellite, f'/aliases/{SSN}', auth=(USERNAME, PASSWORD))

    response = satellite['client'].fetch(
        f'http://127.0.0.1:{satellite["ports"]["api"]}/flows'
    )
    assert json.loads(response.body) == []

    log = satellite['log_path'].read_text()
    assert '/api/save' in log  # Requests are logged, without their contents.
    for secret in [
        SSN,
        PASSWORD,
        base64.b64encode(f'{USERNAME}:{PASSWORD}'.encode()).decode(),
        'Authorization',
    ]:
        assert secret not in log


def test_only_the_public_port_listens_on_all_interfaces(
    satellite,
    listening_addresses,
):
    ports = satellite['ports']
    assert listening_addresses(ports['public']) & ALL_INTERFACES
    for port in [ports['api'], ports['reverse']]:
        addresses = listening_addresses(port)
        assert LOOPBACK in addresses
        assert not addresses & ALL_INTERFACES
    assert listening_addresses(ports['forward']) == set()


class KeepAliveUpstream(FakeUpstream):
    protocol_version = 'HTTP/1.1'  # So the proxy keeps client connections open.


def test_upstream_url_without_inbound_routes(tmp_path):
    FakeUpstream.received_headers.clear()
    upstream = ThreadingHTTPServer(('127.0.0.1', 0), KeepAliveUpstream)
    threading.Thread(target=upstream.serve_forever, daemon=True).start()
    ports = {name: _free_port() for name in ['public', 'api', 'reverse', 'forward']}
    proc = _run_satellite(
        tmp_path,
        SATELLITE_PUBLIC_PORT=str(ports['public']),
        SATELLITE_API_PORT=str(ports['api']),
        SATELLITE_REVERSE_PROXY_PORT=str(ports['reverse']),
        SATELLITE_FORWARD_PROXY_PORT=str(ports['forward']),
        SATELLITE_API_USERNAME=USERNAME,
        SATELLITE_API_PASSWORD=PASSWORD,
        SATELLITE_UPSTREAM_URL=f'http://127.0.0.1:{upstream.server_port}',
    )
    client = HTTPClient()
    api_url = f'http://127.0.0.1:{ports["api"]}'

    def fetch_through_both_ports():
        return [
            client.fetch(f'http://127.0.0.1:{ports[port]}/api/get', raise_error=False)
            for port in ['reverse', 'public']
        ]

    def assert_refused():
        for response in fetch_through_both_ports():
            assert response.code == 503
            assert response.headers['Content-Type'] == 'application/json'
            assert json.loads(response.body)['error']['reason'] == 'No inbound routes'
        assert FakeUpstream.received_headers == []

    try:
        _wait_until_started(proc, client, ports['public'], tmp_path)

        # An empty database must not turn redaction off.
        assert_refused()

        route = json.loads(
            client.fetch(
                f'{api_url}/route',
                method='POST',
                body=json.dumps(CREATE_ROUTE_REQUEST),
                headers={'Content-Type': 'application/json'},
            ).body
        )
        for response in fetch_through_both_ports():
            assert response.code == 200
            assert response.body == b'hello'
        # A client that keeps its connection open.
        kept_open = http.client.HTTPConnection('127.0.0.1', ports['reverse'])
        kept_open.request('GET', '/api/get')
        assert kept_open.getresponse().read() == b'hello'
        kept_open_socket = kept_open.sock
        assert len(FakeUpstream.received_headers) == 3

        client.fetch(f'{api_url}/route/{route["id"]}', method='DELETE')
        FakeUpstream.received_headers.clear()
        assert_refused()
        kept_open.request('GET', '/api/get')
        assert kept_open.getresponse().status == 503
        assert kept_open.sock is kept_open_socket
        assert FakeUpstream.received_headers == []
        kept_open.close()

        log = (tmp_path / 'satellite.log').read_text()
        assert log.count('no inbound routes are configured') == 1
    finally:
        client.close()
        proc.terminate()
        proc.wait(10)
        upstream.shutdown()
        upstream.server_close()


def _status_line(
    satellite, headers: bytes, request: bytes = b'POST /api/save'
) -> bytes:
    with socket.create_connection(
        ('127.0.0.1', satellite['ports']['public']), timeout=10
    ) as sock:
        sock.sendall(request + b' HTTP/1.1\r\nHost: satellite\r\n' + headers + b'\r\n')
        return sock.makefile('rb').readline()


@pytest.mark.parametrize(
    'content_length',
    [b'\xb2', b'9' * 5000],
    ids=['non-ASCII digit', '5000 digits'],
)
def test_malformed_content_length_is_a_bad_request(satellite, content_length):
    status = _status_line(satellite, b'Content-Length: ' + content_length + b'\r\n')
    assert status.startswith(b'HTTP/1.1 400 ')


@pytest.mark.parametrize(
    'content_length',
    [b'+%d' % (MAX_REQUEST_SIZE + 1), b'%d, %d' % ((MAX_REQUEST_SIZE + 1,) * 2)],
    ids=['with a sign', 'repeated'],
)
def test_declared_large_body_is_refused_before_it_is_sent(satellite, content_length):
    status = _status_line(
        satellite,
        b'Content-Length: ' + content_length + b'\r\nExpect: 100-continue\r\n',
    )
    assert status.startswith(b'HTTP/1.1 413 ')


def test_large_body_to_the_api_is_refused_before_it_is_sent(satellite):
    status = _status_line(
        satellite,
        b'Content-Length: %d\r\n' % (MAX_REQUEST_SIZE + 1),
        request=b'POST /aliases',
    )
    assert status.startswith(b'HTTP/1.1 400 ')


@pytest.mark.parametrize(
    'path',
    [
        b'/api/../x',
        b'/api/./x',
        b'/api/x/..',
        b'/api/%2e%2e/x',
        b'/api/%2E./x',
        b'/api/..%2fx',
        b'/api/%252e%252e/x',
        b'/api/..\\x',
        b'/api/.\t./x',
        b'/api/..\t/x',
        b'/api/.\r./x',
        b'/api/..#',
        b'/aliases/..',
        b'/api/..;/x',
        b'/api/.;a=b/x',
        b'/api/%2e%2e;/x',
        b'/api/..%3b/x',
    ],
)
def test_dot_segments_are_refused(satellite, path):
    FakeUpstream.received_paths.clear()
    status = _status_line(satellite, b'', request=b'GET ' + path)
    assert status.startswith(b'HTTP/1.1 400 ')
    assert FakeUpstream.received_paths == []


def test_path_encoded_many_times_is_refused_quickly(satellite):
    FakeUpstream.received_paths.clear()
    # Each decode takes off one "25", so without a cap this takes seconds.
    path = b'/api/%' + b'25' * 30_000 + b'41'
    start = time.monotonic()
    status = _status_line(satellite, b'', request=b'GET ' + path)
    assert status.startswith(b'HTTP/1.1 400 ')
    assert time.monotonic() - start < 1
    assert FakeUpstream.received_paths == []


def test_path_encoded_a_few_times_passes(satellite):
    FakeUpstream.received_paths.clear()
    path = '/api/a%252520b'
    assert _fetch(satellite, path).code == 200
    assert FakeUpstream.received_paths == [path]


def test_target_that_is_not_a_url_is_a_bad_request(satellite):
    status = _status_line(satellite, b'', request=b'GET [')
    assert status.startswith(b'HTTP/1.1 400 ')


def test_dots_within_a_segment_pass(satellite):
    FakeUpstream.received_paths.clear()
    path = '/api/v1.2/...x/.well-known/a..b/a;b=..'
    assert _fetch(satellite, path).code == 200
    assert FakeUpstream.received_paths == [path]


@pytest.mark.parametrize('protocol', ['http', 'https, http', 'http, https', ''])
def test_plain_http_is_refused(satellite, protocol):
    FakeUpstream.received_bodies.clear()
    headers = {'X-Forwarded-Proto': protocol}

    response = _post_json(satellite, '/api/save', {'ssn': SSN}, headers=headers)
    assert response.code == 403
    assert response.body == b'Use https.'
    assert 'Location' not in response.headers
    assert FakeUpstream.received_bodies == []

    response = _fetch(
        satellite, '/aliases?q=tok_unknown', auth=(USERNAME, PASSWORD), headers=headers
    )
    assert response.code == 403


@pytest.mark.parametrize(
    'size', [2 * 1024 * 1024, MAX_REQUEST_SIZE + 1], ids=['2 MiB', 'over the limit']
)
def test_refusal_comes_after_the_body(satellite, size):
    # A refusal sent while the client still sends would break the connection,
    # which Heroku's router turns into a 503.
    FakeUpstream.received_paths.clear()
    body = b'x' * size
    with socket.create_connection(
        ('127.0.0.1', satellite['ports']['public']), timeout=10
    ) as sock:
        sock.sendall(
            b'POST /api/save HTTP/1.1\r\nHost: satellite\r\n'
            b'X-Forwarded-Proto: http\r\nContent-Length: %d\r\n\r\n' % len(body)
        )
        for start in range(0, len(body), 64 * 1024):
            sock.sendall(body[start : start + 64 * 1024])
            time.sleep(0.001)
        # The connection then serves the next request.
        sock.sendall(b'GET /api/get HTTP/1.1\r\nHost: satellite\r\n\r\n')
        stream = sock.makefile('rb')
        statuses = []
        for _ in range(2):
            statuses.append(stream.readline())
            headers = HTTPHeaders()
            while True:
                line = stream.readline()
                if line in (b'\r\n', b''):
                    break
                headers.parse_line(line.decode())
            stream.read(int(headers.get('Content-Length', 0)))
    assert statuses[0].startswith(b'HTTP/1.1 403 ')
    assert statuses[1].startswith(b'HTTP/1.1 200 ')
    assert FakeUpstream.received_paths == ['/api/get']


@pytest.mark.parametrize('protocol', ['https', 'HTTPS', 'https, https', 'https,https'])
def test_https_passes(satellite, protocol):
    headers = {'X-Forwarded-Proto': protocol}
    response = _post_json(satellite, '/api/save', {'ssn': SSN}, headers=headers)
    assert response.code == 201
    response = _fetch(
        satellite, '/aliases?q=tok_unknown', auth=(USERNAME, PASSWORD), headers=headers
    )
    assert response.code == 200


class TestReverseProxyDown(AsyncHTTPTestCase):
    def get_app(self):
        return PublicApplication(
            SatelliteConfig(
                api_password=PASSWORD,
                api_username=USERNAME,
                public_port=1,
                reverse_proxy_port=_free_port(),  # Nothing listens there.
            )
        )

    def test_answers_502_without_logging_the_query(self):
        with self.assertLogs() as logs:
            response = self.fetch(f'/api/save?ssn={SSN}')
        self.assertEqual(response.code, 502)
        self.assertNotIn(SSN, '\n'.join(logs.output))


class ControlCharacterUpstream(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.send_header('Content-Length', '0')
        self.send_header('X-Value', f'{SSN}\x01\x1fend')
        self.end_headers()

    def log_message(self, *args):
        pass


class TestReverseProxyHeaders(AsyncHTTPTestCase):
    def setUp(self):
        self.upstream = ThreadingHTTPServer(('127.0.0.1', 0), ControlCharacterUpstream)
        threading.Thread(target=self.upstream.serve_forever, daemon=True).start()
        super().setUp()

    def tearDown(self):
        super().tearDown()
        self.upstream.shutdown()
        self.upstream.server_close()

    def get_app(self):
        return PublicApplication(
            SatelliteConfig(
                api_password=PASSWORD,
                api_username=USERNAME,
                public_port=1,
                reverse_proxy_port=self.upstream.server_port,
            )
        )

    def test_passes_control_characters_as_spaces(self):
        with self.assertLogs() as logs:
            response = self.fetch('/api/get')
        self.assertEqual(response.code, 200)
        self.assertEqual(response.headers['X-Value'], f'{SSN}  end')
        self.assertNotIn(SSN, '\n'.join(logs.output))


class SizedUpstream(BaseHTTPRequestHandler):
    """
    Answers GET /<n> with n bytes, after X-Delay seconds, and echoes a POST.
    With X-Stall, it waits that many seconds before sending the last byte.
    """

    received_paths = []

    def do_GET(self):
        self.received_paths.append(self.path)
        time.sleep(float(self.headers.get('X-Delay', 0)))
        self._respond(b'x' * int(self.path.split('/')[-1]))

    def do_POST(self):
        self._respond(self.rfile.read(int(self.headers['Content-Length'])))

    def _respond(self, body: bytes):
        self.send_response(200)
        self.send_header('Content-Length', str(len(body)))
        self.end_headers()
        stall = float(self.headers.get('X-Stall', 0))
        try:
            self.wfile.write(body[:-1] if stall else body)
            if stall:
                self.wfile.flush()
                time.sleep(stall)
                self.wfile.write(body[-1:])
        except ConnectionError:
            pass  # Satellite stopped reading.

    def log_message(self, *args):
        pass


class SizedUpstreamTestCase(AsyncHTTPTestCase):
    CONFIG = {}  # Settings other than the defaults.
    PATCHES = {}  # Names in satellite.web_application, and their test values.

    def setUp(self):
        SizedUpstream.received_paths.clear()
        self.upstream = ThreadingHTTPServer(('127.0.0.1', 0), SizedUpstream)
        threading.Thread(target=self.upstream.serve_forever, daemon=True).start()
        for name, value in self.PATCHES.items():
            patcher = mock.patch(f'satellite.web_application.{name}', value)
            patcher.start()
            self.addCleanup(patcher.stop)
        super().setUp()

    def tearDown(self):
        super().tearDown()
        self.upstream.shutdown()
        self.upstream.server_close()

    def get_app(self):
        return PublicApplication(
            SatelliteConfig(
                api_password=PASSWORD,
                api_username=USERNAME,
                public_port=1,
                reverse_proxy_port=self.upstream.server_port,
                **self.CONFIG,
            )
        )


class TestReverseProxyLimits(SizedUpstreamTestCase):
    LIMIT = 1000
    CONFIG = {'max_request_size': LIMIT}
    PATCHES = {'MAX_RESPONSE_SIZE': LIMIT, 'REQUEST_TIMEOUT': 1}

    def test_request_body_up_to_the_limit(self):
        body = b'x' * self.LIMIT
        response = self.fetch('/api/echo', method='POST', body=body)
        self.assertEqual(response.code, 200)
        self.assertEqual(response.body, body)

        response = self.fetch('/api/echo', method='POST', body=body + b'x')
        self.assertEqual(response.code, 413)
        self.assertIn(b'larger than 1000 bytes', response.body)

    def test_chunked_request_body_over_the_limit(self):
        async def produce(write):
            for _ in range(3):
                await write(b'x' * 400)

        response = self.fetch(
            '/api/echo',
            method='POST',
            body_producer=produce,
            headers={'Transfer-Encoding': 'chunked'},
        )
        self.assertEqual(response.code, 413)
        self.assertIn(b'larger than 1000 bytes', response.body)

    def test_response_up_to_the_limit(self):
        response = self.fetch(f'/api/{self.LIMIT}')
        self.assertEqual(response.code, 200)
        self.assertEqual(response.body, b'x' * self.LIMIT)

        response = self.fetch(f'/api/{self.LIMIT + 1}')
        self.assertEqual(response.code, 502)
        self.assertIn(b'larger than 1000 bytes', response.body)

    def test_response_over_the_limit_is_not_read_to_the_end(self):
        # The upstream sends more than the limit, then stalls for longer than
        # the timeout before the response's last byte.
        with self.assertLogs(level='WARNING') as logs:
            response = self.fetch(f'/api/{self.LIMIT * 3}', headers={'X-Stall': '2'})
        self.assertEqual(response.code, 502)
        self.assertIn(b'larger than 1000 bytes', response.body)
        self.assertLess(response.request_time, 1)
        # Not logged as an uncaught exception.
        self.assertNotIn('tornado.application', {r.name for r in logs.records})

    def test_slow_upstream(self):
        response = self.fetch('/api/0', headers={'X-Delay': '2'})
        self.assertEqual(response.code, 504)
        self.assertIn(b'did not answer within 1 seconds', response.body)


class TestReverseProxyRealSizeLimit(SizedUpstreamTestCase):
    # Tornado's own limits are as large as Satellite's, so only the real one
    # shows that Satellite's clear answers come first.

    def test_chunked_request_body_over_the_limit(self):
        async def produce(write):
            for _ in range(MAX_REQUEST_SIZE // 2 ** 20):
                await write(b'x' * 2 ** 20)
            await write(b'x')

        response = self.fetch(
            '/api/echo',
            method='POST',
            body_producer=produce,
            headers={'Transfer-Encoding': 'chunked'},
        )
        self.assertEqual(response.code, 413)
        self.assertIn(f'larger than {MAX_REQUEST_SIZE} bytes'.encode(), response.body)

    def test_response_over_the_limit(self):
        response = self.fetch(f'/api/{MAX_RESPONSE_SIZE + 1}')
        self.assertEqual(response.code, 502)
        self.assertIn(f'larger than {MAX_RESPONSE_SIZE} bytes'.encode(), response.body)


class TestReverseProxyRateLimit(SizedUpstreamTestCase):
    CONFIG = {'rate_limit_per_minute': 3}
    PATCHES = {'RATE_LIMIT_WINDOW': 0.5}

    def _get(self, *forwarded_for: str, path: str = '/api/0'):
        headers = HTTPHeaders()
        for line in forwarded_for:
            headers.add('X-Forwarded-For', line)
        return self.fetch(path, headers=headers)

    def test_limits_each_caller(self):
        for _ in range(3):
            self.assertEqual(self._get('203.0.113.1').code, 200)

        response = self._get('203.0.113.1')
        self.assertEqual(response.code, 429)
        self.assertEqual(response.headers['Retry-After'], '1')
        # The proxy in front adds the caller last, after any address the
        # caller sent itself.
        self.assertEqual(self._get('198.51.100.7, 203.0.113.1').code, 429)
        self.assertEqual(len(SizedUpstream.received_paths), 3)

        self.assertEqual(self._get('203.0.113.1, 203.0.113.2').code, 200)
        self.assertEqual(self.fetch('/healthz').code, 200)
        self.assertEqual(self._get('203.0.113.1', path='/aliases').code, 401)

        time.sleep(0.5)
        self.assertEqual(self._get('203.0.113.1').code, 200)

    def test_one_caller_without_a_proxy(self):
        for _ in range(3):
            self.assertEqual(self._get().code, 200)
        self.assertEqual(self._get().code, 429)

    def test_one_ipv6_caller_holds_a_64(self):
        for address in ['2001:db8::1', '2001:db8::2', '2001:db8::ffff:1']:
            self.assertEqual(self._get(address).code, 200)
        self.assertEqual(self._get('2001:db8::3').code, 429)
        self.assertEqual(self._get('2001:db8:0:1::1').code, 200)

    def test_ipv4_callers_written_as_ipv6_are_counted_apart(self):
        for _ in range(3):
            self.assertEqual(self._get('::ffff:203.0.113.1').code, 200)
        self.assertEqual(self._get('::ffff:203.0.113.1').code, 429)
        self.assertEqual(self._get('203.0.113.1').code, 429)
        self.assertEqual(self._get('::ffff:203.0.113.2').code, 200)

    def test_a_value_that_is_not_an_address_does_not_make_a_new_caller(self):
        for junk in ['one', 'two', '203.0.113.1, three']:
            self.assertEqual(self._get(junk).code, 200)
        self.assertEqual(self._get('four').code, 429)
        self.assertEqual(self._get().code, 429)  # The connection's address.

    def test_callers_over_the_maximum_share_one_count(self):
        with mock.patch('satellite.web_application.MAX_COUNTED_CALLERS', 1):
            for last in [1, 2, 3, 4]:
                self.assertEqual(self._get(f'203.0.113.{last}').code, 200)
            self.assertEqual(self._get('203.0.113.5').code, 429)
            self.assertEqual(self._get('203.0.113.1').code, 200)

    def test_the_caller_is_last_across_lines(self):
        # A proxy may add the caller on a line of its own.
        for _ in range(3):
            self.assertEqual(self._get('198.51.100.7', '203.0.113.1').code, 200)
        self.assertEqual(self._get('203.0.113.1').code, 429)
        self.assertEqual(self._get('203.0.113.1', '198.51.100.7').code, 200)


class TestReverseProxyQueue(SizedUpstreamTestCase):
    PATCHES = {'REQUEST_TIMEOUT': 1}

    def get_app(self):
        # One request at a time, and a queue timeout shorter than the request
        # timeout, as Tornado's 20 seconds are shorter than Satellite's 300.
        def one_client(**kwargs):
            return AsyncHTTPClient(
                **{**kwargs, 'max_clients': 1, 'defaults': {'connect_timeout': 0.5}}
            )

        with mock.patch('satellite.web_application.AsyncHTTPClient', one_client):
            return super().get_app()

    def test_only_a_slow_upstream_is_a_timeout(self):
        async def fetch_both():
            slow = self.http_client.fetch(
                self.get_url('/api/0'),
                headers={'X-Delay': '2'},
                raise_error=False,
            )
            await gen.sleep(0.2)
            queued = await self.http_client.fetch(
                self.get_url('/api/0'),
                raise_error=False,
            )
            return await slow, queued

        slow, queued = self.io_loop.run_sync(fetch_both)
        self.assertEqual(slow.code, 504)
        # It never reached the upstream, so it is not the upstream's timeout.
        self.assertEqual(queued.code, 502)


class CrashingHandler(QuietErrorsMixin, RequestHandler):
    def get(self):
        raise ValueError(f'Bad value: {SSN}')


class TestQuietErrors(AsyncHTTPTestCase):
    def get_app(self):
        return Application([(r'/crash', CrashingHandler)])

    def test_logs_a_crash_without_its_message(self):
        with self.assertLogs() as logs:
            response = self.fetch('/crash')
        self.assertEqual(response.code, 500)
        log = '\n'.join(logs.output)
        self.assertIn('Uncaught exception in GET /crash: ValueError', log)
        self.assertIn("raise ValueError(f'Bad value: {SSN}')", log)  # The stack.
        self.assertNotIn(SSN, log)


def test_refuses_to_start_without_a_password(tmp_path):
    proc = _run_satellite(
        tmp_path,
        SATELLITE_PUBLIC_PORT=str(_free_port()),
        SATELLITE_API_USERNAME=USERNAME,
    )

    assert proc.wait(30) != 0
    assert 'SATELLITE_API_PASSWORD' in (tmp_path / 'satellite.log').read_text()
