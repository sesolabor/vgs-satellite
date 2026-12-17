import os
import subprocess
import sys
import traceback
from pathlib import Path

import pytest
from alembic.script import ScriptDirectory
from sqlalchemy import create_engine, inspect

from satellite import db
from satellite.db.models import Base


@pytest.fixture(autouse=True)
def restore_engine(monkeypatch):
    # db.configure replaces the engine every other test uses.
    monkeypatch.setattr(db, '_engine', db._engine)
    monkeypatch.setattr(db, '_Session', db._Session)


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


def _make_db_at_revision(db_path, revision):
    db.configure(str(db_path))
    engine = db.get_engine()
    Base.metadata.create_all(engine)
    engine.execute('DROP INDEX ix_aliases_public_alias')
    engine.execute('CREATE TABLE alembic_version (version_num VARCHAR(32))')
    engine.execute('INSERT INTO alembic_version VALUES (?)', revision)
    return engine


def test_existing_db_is_upgraded(tmp_path):
    engine = _make_db_at_revision(tmp_path / 'db.sqlite', 'fe38630490f9')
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
    engine = _make_db_at_revision(tmp_path / 'db.sqlite', 'a11347ab93be')
    for table in ['aliases', 'rule_entries']:
        engine.execute(f'DROP TABLE {table}')
        engine.execute(f'CREATE TABLE {table} (id VARCHAR PRIMARY KEY)')

    db.init()

    assert _version(engine) == HEAD
    columns = {column['name'] for column in inspect(engine).get_columns('aliases')}
    assert {'expires_at', 'public_alias'} <= columns
    columns = {column['name'] for column in inspect(engine).get_columns('rule_entries')}
    assert {'operations', 'transformer_config_map'} <= columns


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
