import base64
import json
import os
import socket
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest
from tornado.httpclient import HTTPClient


APP_PATH = Path(__file__).parents[2] / 'app.py'
USERNAME = 'satellite-user'
PASSWORD = 'correct-horse-battery'
SSN = '123-45-6789'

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
      phase: REQUEST
      public_token_generator: UUID
      targets: [body]
      token_manager: PERSISTENT
      transformer: JSON_PATH
      transformer_config: ['$.ssn']
"""


class FakeUpstream(BaseHTTPRequestHandler):
    """Echoes the request body, or answers 401 when asked to."""

    received_bodies = []

    def do_POST(self):
        body = self.rfile.read(int(self.headers['Content-Length']))
        self.received_bodies.append(body)
        if self.headers.get('X-Answer') == '401':
            self._respond(401, b'{"error": "unauthorized"}')
        else:
            self._respond(201, body)

    def _respond(self, status: int, body: bytes):
        self.send_response(status)
        self.send_header('Content-Type', 'application/json')
        self.send_header('Content-Length', str(len(body)))
        self.send_header('X-Upstream', 'fake')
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


def _listening_addresses(port: int) -> set:
    """Local addresses a TCP socket listens on for the port, from /proc."""
    addresses = set()
    for path in ['/proc/net/tcp', '/proc/net/tcp6']:
        if not Path(path).exists():
            continue
        for line in Path(path).read_text().splitlines()[1:]:
            local, state = line.split()[1], line.split()[3]
            address, local_port = local.split(':')
            if state == '0A' and int(local_port, 16) == port:
                addresses.add(address)
    return addresses


@pytest.fixture(scope='module')
def satellite(tmp_path_factory):
    tmp_path = tmp_path_factory.mktemp('public-mode')

    upstream = ThreadingHTTPServer(('127.0.0.1', 0), FakeUpstream)
    threading.Thread(target=upstream.serve_forever, daemon=True).start()

    entries = ''.join(
        ROUTE_ENTRY.format(path=path, operation=operation)
        for path, operation in [('/api/save', 'REDACT'), ('/api/reveal', 'ENRICH')]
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
        deadline = time.monotonic() + 30
        while True:
            try:
                client.fetch(f'http://127.0.0.1:{ports["public"]}/healthz')
                break
            except ConnectionRefusedError:
                pass
            assert proc.poll() is None, (tmp_path / 'satellite.log').read_text()
            assert time.monotonic() < deadline, 'Satellite did not start.'
            time.sleep(0.5)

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
    assert _fetch(satellite, '/healthz', auth=auth).code == 200
    assert _fetch(satellite, '/healthz', auth=auth).body == b''
    response = _post_json(satellite, '/api/save', {'ssn': SSN}, auth=auth)
    assert response.code == 201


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

    response = _post_json(
        satellite,
        '/api/reveal',
        {'ssn': token},
        headers={'X-Answer': '401'},
    )
    assert response.code == 401
    assert response.body == b'{"error": "unauthorized"}'


def test_large_body_through_the_proxy(satellite):
    padding = 'x' * 5_000_000
    response = _post_json(satellite, '/api/save', {'ssn': SSN, 'padding': padding})
    assert response.code == 201
    body = json.loads(response.body)
    assert body['padding'] == padding
    assert body['ssn'] != SSN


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


@pytest.mark.skipif(not Path('/proc/net/tcp').exists(), reason='Linux only')
def test_only_the_public_port_listens_on_all_interfaces(satellite):
    all_interfaces = {'00000000', '00000000000000000000000000000000'}
    loopback = '0100007F'
    ports = satellite['ports']
    assert _listening_addresses(ports['public']) & all_interfaces
    for port in [ports['api'], ports['reverse']]:
        addresses = _listening_addresses(port)
        assert loopback in addresses
        assert not addresses & all_interfaces
    assert _listening_addresses(ports['forward']) == set()


@pytest.mark.parametrize('password', [None, ''])
def test_refuses_to_start_without_a_password(tmp_path, password):
    env = {
        'SATELLITE_PUBLIC_PORT': str(_free_port()),
        'SATELLITE_API_USERNAME': USERNAME,
    }
    if password is not None:
        env['SATELLITE_API_PASSWORD'] = password

    proc = _run_satellite(tmp_path, **env)

    assert proc.wait(30) != 0
    assert 'SATELLITE_API_PASSWORD' in (tmp_path / 'satellite.log').read_text()
