import subprocess
import sys
import time
import traceback
from datetime import datetime
from pathlib import Path

import pytest
from alembic.script import ScriptDirectory
from sqlalchemy import inspect, text

from satellite import db
from satellite.db.models import Base
from satellite.routes import manager as route_manager
from .conftest import postgres_url


@pytest.fixture(autouse=True)
def restore_engine(monkeypatch):
    # db.configure replaces the engine every other test uses, and each thread
    # keeps one session, bound to the engine it was made with.
    monkeypatch.setattr(db, '_engine', db._engine)
    monkeypatch.setattr(db, '_Session', db._Session)
    session = getattr(db._session_store, 'session', None)
    if session is not None:
        del db._session_store.session
    yield
    if hasattr(db._session_store, 'session'):
        db._session_store.session.close()
        del db._session_store.session
    if session is not None:
        db._session_store.session = session


@pytest.fixture(params=['sqlite', 'postgresql'])
def empty_db_url(request, tmp_path):
    if request.param == 'sqlite':
        return f'sqlite:///{tmp_path / "db.sqlite"}'
    return postgres_url(request.getfixturevalue('postgres_schemas')('empty'))


def test_db_path_without_db_url(tmp_path):
    db_path = str(tmp_path / 'db.sqlite')
    db.configure(db_path)
    url = db.get_engine().url
    assert url.get_backend_name() == 'sqlite'
    assert url.database == db_path


def test_db_url_takes_precedence_over_db_path(tmp_path):
    db.configure(
        str(tmp_path / 'db.sqlite'),
        'postgresql://user:secret@db.example.com:5433/satellite',
    )
    url = db.get_engine().url
    assert url.drivername == 'postgresql'
    assert url.host == 'db.example.com'
    assert url.port == 5433
    assert url.database == 'satellite'


def test_postgres_scheme_is_rewritten(tmp_path):
    db.configure(
        str(tmp_path / 'db.sqlite'),
        'postgres://user:secret@db.example.com/satellite',
    )
    url = db.get_engine().url
    assert url.drivername == 'postgresql'
    assert url.username == 'user'
    assert url.password == 'secret'
    assert url.database == 'satellite'


@pytest.mark.parametrize(
    'db_url',
    [
        'not a url with s3cr3t',
        # Without "@host" SQLAlchemy reads the password as the port.
        'postgresql://user:s3cr3t/satellite',
    ],
)
def test_invalid_db_url_error_hides_the_password(tmp_path, db_url):
    with pytest.raises(db.InvalidDBURL) as exc_info:
        db.configure(str(tmp_path / 'db.sqlite'), db_url)
    printed = ''.join(
        traceback.format_exception(exc_info.type, exc_info.value, exc_info.tb)
    )
    assert 's3cr3t' not in printed


HEAD = ScriptDirectory(str(Path(db.__file__).parent / 'migrations')).get_current_head()


def _version(engine):
    return engine.execute('SELECT version_num FROM alembic_version').scalar()


def _make_db_at_revision(db_url, revision):
    """Makes the tables as they were at a revision from before the position
    columns, and points the app at them."""
    db.configure(None, db_url)
    engine = db.get_engine()
    Base.metadata.create_all(engine)
    for table in ['rule_chains', 'rule_entries']:
        engine.execute(f'ALTER TABLE {table} DROP COLUMN position')
    if revision != '3f0c1b2a9d4e':
        engine.execute('DROP INDEX ix_aliases_public_alias')
    engine.execute('CREATE TABLE alembic_version (version_num VARCHAR(32))')
    engine.execute(
        text('INSERT INTO alembic_version VALUES (:revision)'), revision=revision
    )
    return engine


def _sqlite_url(db_path):
    return f'sqlite:///{db_path}'


def test_existing_db_is_upgraded(tmp_path):
    engine = _make_db_at_revision(_sqlite_url(tmp_path / 'db.sqlite'), 'fe38630490f9')
    engine.execute("INSERT INTO aliases (id, public_alias) VALUES ('1', 'tok')")

    db.init()

    assert engine.execute('SELECT id FROM aliases').fetchall() == [('1',)]
    assert [index['name'] for index in inspect(engine).get_indexes('aliases')] == [
        'ix_aliases_public_alias'
    ]
    assert _version(engine) == HEAD

    db.init()

    assert _version(engine) == HEAD


def test_db_at_first_revision_is_upgraded(tmp_path):
    # The tables as they were at the first revision, before the migrations
    # that add columns to them and then drop them.
    engine = _make_db_at_revision(_sqlite_url(tmp_path / 'db.sqlite'), 'a11347ab93be')
    for table in ['aliases', 'rule_entries']:
        engine.execute(f'DROP TABLE {table}')
        engine.execute(f'CREATE TABLE {table} (id VARCHAR PRIMARY KEY)')

    db.init()

    assert _version(engine) == HEAD
    columns = {column['name'] for column in inspect(engine).get_columns('aliases')}
    assert {'expires_at', 'public_alias'} <= columns
    columns = {column['name'] for column in inspect(engine).get_columns('rule_entries')}
    assert {'operations', 'transformer_config_map'} <= columns


def test_existing_routes_keep_their_order(empty_db_url):
    # A DB from before routes and filters had a position. Rows created in the
    # same instant were returned in the order they were stored.
    engine = _make_db_at_revision(empty_db_url, '3f0c1b2a9d4e')
    created_at = datetime(2020, 11, 11)
    for route_id in ['route-b', 'route-a', 'route-c']:
        engine.execute(
            text('INSERT INTO rule_chains (id, created_at) VALUES (:id, :created_at)'),
            id=route_id,
            created_at=created_at,
        )
    for filter_id in ['filter-z', 'filter-x', 'filter-y']:
        engine.execute(
            text(
                'INSERT INTO rule_entries (id, created_at, route_id) '
                "VALUES (:id, :created_at, 'route-a')"
            ),
            id=filter_id,
            created_at=created_at,
        )

    db.init()

    assert _version(engine) == HEAD
    routes = route_manager.get_all()
    assert [route.id for route in routes] == ['route-b', 'route-a', 'route-c']
    assert [fltr.id for fltr in routes[1].rule_entries_list] == [
        'filter-z',
        'filter-x',
        'filter-y',
    ]


def test_migrations_find_tables_on_the_whole_search_path(postgres_schemas):
    # The tables are in the second schema on the search path. The first one is
    # empty: it is where new tables would go.
    first, second = postgres_schemas('first', 'second')
    _make_db_at_revision(postgres_url([second]), 'fe38630490f9')
    db.configure(None, postgres_url([first, second]))
    engine = db.get_engine()

    db.init()

    assert _version(engine) == HEAD
    inspector = inspect(engine)
    assert inspector.get_table_names() == []
    assert 'ix_aliases_public_alias' in [
        index['name'] for index in inspector.get_indexes('aliases', schema=second)
    ]
    assert 'position' in [
        column['name'] for column in inspector.get_columns('rule_chains', schema=second)
    ]


INIT_SCRIPT = """
import sys
import time

from satellite import db

db.configure(None, sys.argv[1])
time.sleep(max(0, float(sys.argv[2]) - time.time()))
db.init()
"""


def test_instances_starting_together_on_an_empty_db(postgres_schemas):
    url = postgres_url(postgres_schemas('empty'))
    start_at = str(time.time() + 3)
    instances = [
        subprocess.Popen(
            [sys.executable, '-c', INIT_SCRIPT, url, start_at],
            cwd=Path(db.__file__).parents[2],
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
        )
        for _ in range(4)
    ]
    outputs = [instance.communicate(timeout=60)[0].decode() for instance in instances]

    assert [instance.returncode for instance in instances] == [0] * 4, outputs
    db.configure(None, url)
    assert _version(db.get_engine()) == HEAD
