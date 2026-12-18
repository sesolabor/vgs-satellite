import os
import socket
from pathlib import Path
from tempfile import NamedTemporaryFile
from uuid import uuid4

import pytest
from sqlalchemy import create_engine
from sqlalchemy.engine.url import make_url

from satellite import db


# Set to a Postgres URL to run the tests against Postgres instead of SQLite.
# Tests make their own schemas in that DB and leave the rest of it alone.
POSTGRES_URL = os.environ.get('SATELLITE_TEST_DB_URL')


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


@pytest.fixture
def postgres_schemas():
    """Makes empty schemas in the test Postgres DB.

    Returns a function that takes names and returns the new schemas' names.
    Pass them to postgres_url(). Closes the current thread's DB session before
    dropping the schemas, so a test can use db.get_session().
    """
    if not POSTGRES_URL:
        pytest.skip('Needs Postgres: set SATELLITE_TEST_DB_URL.')

    engine = create_engine(POSTGRES_URL)
    created = []

    def make(*names: str) -> list:
        schemas = [f'satellite_test_{name}_{uuid4().hex[:8]}' for name in names]
        for schema in schemas:
            engine.execute(f'CREATE SCHEMA {schema}')
            created.append(schema)
        return schemas

    yield make

    session = getattr(db._session_store, 'session', None)
    if session is not None:
        session.close()
    for schema in created:
        engine.execute(f'DROP SCHEMA {schema} CASCADE')
    engine.dispose()


def postgres_url(schemas: list) -> str:
    """The test Postgres DB URL, with these schemas as its search path."""
    url = make_url(POSTGRES_URL)
    url.query['options'] = f'-csearch_path={",".join(schemas)}'
    return str(url)


def pytest_sessionstart(session):
    db_url = None
    if POSTGRES_URL:
        engine = create_engine(POSTGRES_URL)
        engine.execute(f'DROP SCHEMA IF EXISTS {_POSTGRES_SCHEMA} CASCADE')
        engine.execute(f'CREATE SCHEMA {_POSTGRES_SCHEMA}')
        engine.dispose()
        db_url = postgres_url([_POSTGRES_SCHEMA])
    db.configure(_db_file.name, db_url)
    db.init()


_db_file = NamedTemporaryFile()
_POSTGRES_SCHEMA = 'satellite_tests'
