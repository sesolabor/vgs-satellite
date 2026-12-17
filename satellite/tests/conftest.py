import socket
from pathlib import Path
from tempfile import NamedTemporaryFile

import pytest

from satellite import db


@pytest.fixture(scope='class')
def snapshot_pytest_unitest_bridge(request):
    request.cls.snapshot_should_update = request.config.option.snapshot_update


@pytest.fixture
def free_port():
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    s.bind(('0.0.0.0', 0))
    portnum = s.getsockname()[1]
    s.close()

    return portnum


@pytest.fixture
def listening_addresses():
    """Returns the local addresses TCP sockets listen on for a port."""
    if not Path('/proc/net/tcp').exists():
        pytest.skip('Reads listening sockets from /proc (Linux only).')

    def addresses(port: int) -> set:
        found = set()
        for path in ['/proc/net/tcp', '/proc/net/tcp6']:
            if not Path(path).exists():
                continue
            for line in Path(path).read_text().splitlines()[1:]:
                fields = line.split()
                address, local_port = fields[1].split(':')
                if fields[3] == '0A' and int(local_port, 16) == port:
                    found.add(address)
        return found

    return addresses


def pytest_configure(config):
    config.addinivalue_line('markers', 'dist: distribution tests')


def pytest_sessionstart(session):
    db.configure(_db_file.name)
    db.init()


_db_file = NamedTemporaryFile()
