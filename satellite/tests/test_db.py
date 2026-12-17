import pytest
from sqlalchemy.exc import OperationalError

from satellite import db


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


def _dropped_connection_error():
    return OperationalError(
        'SELECT 1', {}, Exception('closed'), connection_invalidated=True
    )


def test_call_is_retried_once_after_dropped_connection():
    calls = []

    @db.rollback_on_error
    def query():
        calls.append(1)
        if len(calls) == 1:
            raise _dropped_connection_error()
        return 'result'

    assert query() == 'result'
    assert len(calls) == 2


def test_call_is_not_retried_twice_or_after_other_errors():
    calls = []

    @db.rollback_on_error
    def always_dropped():
        calls.append(1)
        raise _dropped_connection_error()

    with pytest.raises(OperationalError):
        always_dropped()
    assert len(calls) == 2

    calls.clear()

    @db.rollback_on_error
    def failing():
        calls.append(1)
        raise OperationalError('SELECT 1', {}, Exception('syntax'))

    with pytest.raises(OperationalError):
        failing()
    assert len(calls) == 1


def test_invalid_db_url_error_hides_the_url(tmp_path):
    with pytest.raises(db.InvalidDBURL) as exc_info:
        db.configure(str(tmp_path / 'db.sqlite'), 'not a url with s3cr3t')
    assert 's3cr3t' not in str(exc_info.value)
    assert exc_info.value.__cause__ is None
