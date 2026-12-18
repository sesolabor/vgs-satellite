import logging
import os
import subprocess
import sys
import time
import traceback
from datetime import datetime
from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from alembic.script import ScriptDirectory
from sqlalchemy import create_engine, inspect, text
from sqlalchemy.engine.url import make_url

from satellite import db
from satellite.db.models import Base
from satellite.routes import manager as route_manager
from .conftest import POSTGRES_URL, postgres_url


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
def db_urls(request, tmp_path):
    """Returns the URL to make a DB's tables with and the URL the app uses.

    On Postgres the tables go to the second schema on the app's search path.
    """
    if request.param == 'sqlite':
        url = f'sqlite:///{tmp_path / "db.sqlite"}'
        return url, url
    first, second = request.getfixturevalue('postgres_schemas')('first', 'second')
    return postgres_url([second]), postgres_url([first, second])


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


def _columns(engine, table):
    # Finds the table on the search path, wherever create_all() put it.
    return set(engine.execute(f'SELECT * FROM {table} LIMIT 0').keys())


def test_db_at_first_revision_is_upgraded(db_urls):
    setup_url, url = db_urls
    # The tables as they were at the first revision, before the migrations
    # that add columns to them and then drop them.
    engine = _make_db_at_revision(setup_url, 'a11347ab93be')
    for table in ['aliases', 'rule_entries']:
        engine.execute(f'DROP TABLE {table}')
        engine.execute(f'CREATE TABLE {table} (id VARCHAR PRIMARY KEY)')
    db.configure(None, url)
    engine = db.get_engine()

    db.init()

    assert _version(engine) == HEAD
    assert {'expires_at', 'public_alias'} <= _columns(engine, 'aliases')
    assert {'operations', 'transformer_config_map', 'position'} <= _columns(
        engine, 'rule_entries'
    )


def test_existing_routes_keep_their_order(db_urls):
    setup_url, url = db_urls
    # A DB from before routes and filters had a position. Rows created in the
    # same instant were returned in the order they were stored. Alternating
    # times make Postgres sort tied rows out of that order unless told to.
    engine = _make_db_at_revision(setup_url, '3f0c1b2a9d4e')
    earlier, later = datetime(2020, 11, 11), datetime(2020, 11, 12)
    route_ids = [f'route-{n}' for n in range(10)]
    filter_ids = [f'filter-{n}' for n in range(10)]
    for n, route_id in enumerate(route_ids):
        engine.execute(
            text('INSERT INTO rule_chains (id, created_at) VALUES (:id, :created_at)'),
            id=route_id,
            created_at=earlier if n % 2 else later,
        )
    for n, filter_id in enumerate(filter_ids):
        engine.execute(
            text(
                'INSERT INTO rule_entries (id, created_at, route_id) '
                "VALUES (:id, :created_at, 'route-1')"
            ),
            id=filter_id,
            created_at=earlier if n % 2 else later,
        )
    db.configure(None, url)
    engine = db.get_engine()

    db.init()

    assert _version(engine) == HEAD
    routes = route_manager.get_all()
    assert [route.id for route in routes] == route_ids[1::2] + route_ids[0::2]
    assert [fltr.id for fltr in routes[0].rule_entries_list] == (
        filter_ids[1::2] + filter_ids[0::2]
    )


def _insert(engine, table, row_id, position, created_at, route_id=None):
    columns = 'id, position, created_at' + (', route_id' if route_id else '')
    values = ':id, :position, :created_at' + (', :route_id' if route_id else '')
    engine.execute(
        text(f'INSERT INTO {table} ({columns}) VALUES ({values})'),
        id=row_id,
        position=position,
        created_at=created_at,
        route_id=route_id,
    )


def _positions(engine, table):
    return dict(engine.execute(f'SELECT id, position FROM {table}').fetchall())


def test_upgrade_stopped_after_adding_positions_is_finished(db_urls):
    setup_url, url = db_urls
    engine = _make_db_at_revision(setup_url, '3f0c1b2a9d4e')
    # SQLite commits each statement of a migration on its own, so a run
    # stopped before it recorded the revision can leave this behind.
    for table in ['rule_chains', 'rule_entries']:
        engine.execute(f'ALTER TABLE {table} ADD COLUMN position INTEGER')
    earlier, later = datetime(2020, 11, 11), datetime(2020, 11, 12)
    _insert(engine, 'rule_chains', 'route-z', 0, earlier)
    _insert(engine, 'rule_chains', 'route-a', None, later)
    _insert(engine, 'rule_entries', 'filter-a', None, earlier, 'route-z')
    db.configure(None, url)
    engine = db.get_engine()

    db.init()

    assert _version(engine) == HEAD
    assert _positions(engine, 'rule_chains') == {'route-z': 0, 'route-a': 1}
    assert _positions(engine, 'rule_entries') == {'filter-a': 0}


def test_init_fills_in_missing_positions(db_urls):
    # An instance running a version from before positions stores none.
    _, url = db_urls
    db.configure(None, url)
    engine = db.get_engine()
    db.init()
    earlier, later = datetime(2020, 11, 11), datetime(2020, 11, 12)
    _insert(engine, 'rule_chains', 'route-m', 0, later)
    _insert(engine, 'rule_chains', 'route-z', None, earlier)
    _insert(engine, 'rule_chains', 'route-a', None, later)
    _insert(engine, 'rule_entries', 'filter-m', 0, later, 'route-m')
    _insert(engine, 'rule_entries', 'filter-z', None, earlier, 'route-m')
    _insert(engine, 'rule_entries', 'filter-a', None, later, 'route-m')
    _insert(engine, 'rule_entries', 'filter-y', None, later, 'route-z')
    order_before = [route.id for route in route_manager.get_all()]

    db.init()

    assert _positions(engine, 'rule_chains') == {
        'route-m': 0,
        'route-z': 1,
        'route-a': 2,
    }
    assert _positions(engine, 'rule_entries') == {
        'filter-m': 0,
        'filter-z': 1,
        'filter-a': 2,
        'filter-y': 0,
    }
    assert [route.id for route in route_manager.get_all()] == order_before


def test_downgrade_keeps_routes_and_filters(db_urls):
    _, url = db_urls
    db.configure(None, url)
    engine = db.get_engine()
    db.init()
    engine.execute("INSERT INTO rule_chains (id, position) VALUES ('route', 0)")
    for position in range(3):
        engine.execute(
            text(
                'INSERT INTO rule_entries (id, route_id, position) '
                "VALUES (:id, 'route', :position)"
            ),
            id=f'filter-{position}',
            position=position,
        )

    command.downgrade(_alembic_config(), '3f0c1b2a9d4e')

    assert _version(engine) == '3f0c1b2a9d4e'
    assert engine.execute('SELECT count(*) FROM rule_chains').scalar() == 1
    assert engine.execute('SELECT count(*) FROM rule_entries').scalar() == 3
    assert 'position' not in _columns(engine, 'rule_chains')


def _alembic_config():
    config = Config()
    config.set_main_option(
        'script_location', str(Path(db.__file__).parent / 'migrations')
    )
    return config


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


def test_init_keeps_its_lock_while_the_server_ends_idle_transactions(
    postgres_schemas, monkeypatch
):
    url = make_url(postgres_url(postgres_schemas('empty')))
    url.query['options'] += ' -cidle_in_transaction_session_timeout=500'
    db.configure(None, str(url))
    observer = create_engine(POSTGRES_URL)
    lock_counts = []
    stamp = command.stamp

    def slow_stamp(*args, **kwargs):
        time.sleep(1.5)
        lock_counts.append(
            observer.execute(
                "SELECT count(*) FROM pg_locks WHERE locktype = 'advisory' "
                'AND classid = 1518206977 AND objsubid = 2'
            ).scalar()
        )
        return stamp(*args, **kwargs)

    monkeypatch.setattr(command, 'stamp', slow_stamp)

    db.init()

    observer.dispose()
    assert lock_counts == [1]
    assert _version(db.get_engine()) == HEAD


def test_init_stops_waiting_for_the_startup_lock(postgres_schemas, monkeypatch, caplog):
    url = make_url(postgres_url(postgres_schemas('empty')))
    # Fail instead of hanging if init waits for the lock without a deadline.
    url.query['options'] += ' -cstatement_timeout=10000'
    db.configure(None, str(url))
    monkeypatch.setattr(db, 'INIT_LOCK_TIMEOUT', 2)
    caplog.set_level(logging.INFO)
    other = create_engine(str(url))
    with other.connect() as other_connection:
        other_connection.execute(
            'SELECT pg_advisory_lock(1518206977, hashtext(current_schema()))'
        )

        with pytest.raises(db.DBInitLockTimeout):
            db.init()

    other.dispose()
    assert 'Waiting for another Satellite to finish setting up the DB' in caplog.text


@pytest.mark.parametrize('setup_fails', [False, True])
def test_init_survives_losing_its_lock_connection(
    postgres_schemas, monkeypatch, caplog, setup_fails
):
    db.configure(None, postgres_url(postgres_schemas('empty')))
    observer = create_engine(POSTGRES_URL)
    stamp = command.stamp

    def stamp_after_losing_the_lock(*args, **kwargs):
        # As if the server or the network closed the idle lock connection.
        observer.execute(
            "SELECT pg_terminate_backend(pid) FROM pg_locks WHERE "
            "locktype = 'advisory' AND classid = 1518206977 AND objsubid = 2"
        )
        if setup_fails:
            raise db.DBVersionMismatch('The setup failed.')
        return stamp(*args, **kwargs)

    monkeypatch.setattr(command, 'stamp', stamp_after_losing_the_lock)

    if setup_fails:
        with pytest.raises(db.DBVersionMismatch):
            db.init()
    else:
        db.init()
        assert _version(db.get_engine()) == HEAD

    observer.dispose()
    assert 'Unable to release the DB startup lock' in caplog.text


def test_init_does_not_wait_for_a_satellite_in_another_schema(postgres_schemas):
    mine, other = postgres_schemas('mine', 'other')
    other_engine = create_engine(postgres_url([other]))
    url = make_url(postgres_url([mine]))
    # Fail instead of hanging if init waits for the other schema's lock.
    url.query['options'] += ' -cstatement_timeout=3000'
    db.configure(None, str(url))
    with other_engine.connect() as other_connection:
        other_connection.execute(
            "SELECT pg_advisory_lock(1518206977, hashtext(current_schema()))"
        )

        db.init()

        assert _version(db.get_engine()) == HEAD
    other_engine.dispose()


@pytest.mark.parametrize(
    'env',
    [
        # The public port given by the --public-port option, or not set.
        {},
        {'SATELLITE_PUBLIC_PORT': '8080', 'SATELLITE_API_PASSWORD': 'password'},
    ],
)
def test_migrations_ignore_the_api_credentials(tmp_path, env):
    # The migrations read only the DB settings, so the API credentials in the
    # config file can't stop them, whether the app would accept them or not.
    (tmp_path / 'config.yml').write_text('api_username: satellite\n')
    alembic_ini = tmp_path / 'alembic.ini'
    alembic_ini.write_text(
        '[alembic]\n'
        f'script_location = {Path(db.__file__).parent / "migrations"}\n'
        '[loggers]\nkeys = root\n'
        '[handlers]\nkeys =\n'
        '[formatters]\nkeys =\n'
        '[logger_root]\nlevel = WARN\nhandlers =\n'
    )
    script = (
        'import sys\n'
        'from alembic import command\n'
        'from alembic.config import Config\n'
        'command.stamp(Config(sys.argv[1]), "head")\n'
    )

    result = subprocess.run(
        [sys.executable, '-c', script, str(alembic_ini)],
        env={
            **{
                name: value
                for name, value in os.environ.items()
                if not name.startswith('SATELLITE_')
            },
            'PYTHONPATH': str(Path(db.__file__).parents[2]),
            'SATELLITE_DIR': str(tmp_path),
            'SATELLITE_DB_PATH': str(tmp_path / 'db.sqlite'),
            **env,
        },
        capture_output=True,
        text=True,
    )

    assert result.returncode == 0, result.stderr
    engine = create_engine(f'sqlite:///{tmp_path / "db.sqlite"}')
    assert _version(engine) == HEAD
