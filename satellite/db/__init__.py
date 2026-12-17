import os
import threading
from functools import wraps
from pathlib import Path

from alembic import command
from alembic.config import Config
from alembic.util.exc import CommandError
from sqlalchemy import create_engine
from sqlalchemy import event
from sqlalchemy import exc as sa_exc
from sqlalchemy import inspect
from sqlalchemy.engine.url import make_url
from sqlalchemy.orm import sessionmaker
from sqlalchemy.orm.session import Session

from .models import Base


class DBVersionMismatch(Exception):
    pass


class InvalidDBURL(Exception):
    pass


def configure(db_path: str, db_url: str = None):
    global _engine
    global _Session

    if db_url:
        # SQLAlchemy only understands "postgresql://", while some hosts hand
        # out "postgres://" URLs.
        if db_url.startswith('postgres://'):
            db_url = 'postgresql://' + db_url[len('postgres://') :]
        try:
            url = make_url(db_url)
        except sa_exc.ArgumentError:
            # The original error contains the URL with its password.
            raise InvalidDBURL('Unable to parse the DB URL.') from None
    else:
        url = make_url(f'sqlite:///{db_path}')

    if url.get_backend_name() == 'sqlite':
        _engine = create_engine(url, connect_args={'check_same_thread': False})
        event.listen(_engine, 'connect', _enable_sqlite_foreign_keys)
    else:
        _engine = create_engine(url, pool_pre_ping=True)
        event.listen(_engine, 'connect', _remember_connection_pid)
        event.listen(_engine, 'checkout', _check_connection_pid)

    _Session = sessionmaker(bind=_engine)


def get_engine():
    return _engine


def get_session() -> Session:
    if not hasattr(_session_store, 'session'):
        _session_store.session = _Session()
    return _session_store.session


def rollback_on_error(func):
    """Roll the current session back if the call fails.

    Otherwise a failed statement leaves the thread's session unusable for every
    later call. A session keeps its connection between calls, so a connection
    the DB dropped meanwhile (e.g. after a restart or an idle timeout) only
    shows up as an error here: the call is retried once on a new connection.
    """

    @wraps(func)
    def wrapper(*args, **kwargs):
        for attempt in range(2):
            try:
                return func(*args, **kwargs)
            except Exception as exc:
                get_session().rollback()
                dropped = (
                    isinstance(exc, sa_exc.DBAPIError) and exc.connection_invalidated
                )
                if attempt or not dropped:
                    raise

    return wrapper


def init():
    alembic_cfg = Config()
    alembic_cfg.set_main_option(
        'script_location',
        str(Path(__file__).parent / 'migrations'),
    )
    existing_tables = set(inspect(_engine).get_table_names())
    if existing_tables & set(Base.metadata.tables):
        # DB was initialized before. Applying migrations.
        try:
            command.upgrade(alembic_cfg, 'head')
        except CommandError as exc:
            if str(exc).startswith("Can't locate revision identified by"):
                if _engine.url.get_backend_name() == 'sqlite':
                    reset_hint = (
                        f'removing the DB file ({_engine.url.database}) or '
                        'pointing the app to an another DB file path'
                    )
                else:
                    reset_hint = 'pointing the app to an another DB'
                raise DBVersionMismatch(
                    'Looks like DB version is newer than version of the app. '
                    f'Please update the app or reset the DB by {reset_hint}.'
                ) from exc
            raise
    else:
        # We have a fresh DB. Stamping with the latest version.
        command.stamp(alembic_cfg, 'head')

    # Creates the tables of a fresh DB and the ones some migrations dropped
    Base.metadata.create_all(_engine)


def update_model(model: Base, data: dict, exclude_fields=None):
    for name, value in data.items():
        exclude = exclude_fields and name in exclude_fields
        if not exclude and name in model.__table__.columns:
            setattr(model, name, value)


def _enable_sqlite_foreign_keys(dbapi_connection, connection_record):
    cursor = dbapi_connection.cursor()
    cursor.execute('PRAGMA foreign_keys=ON')
    cursor.close()


# Proxies run in forked processes. A forked process must not reuse a
# connection opened by its parent, since both would talk over the same socket.
# See "Using Connection Pools with Multiprocessing" in SQLAlchemy docs.
def _remember_connection_pid(dbapi_connection, connection_record):
    connection_record.info['pid'] = os.getpid()


def _check_connection_pid(dbapi_connection, connection_record, connection_proxy):
    pid = os.getpid()
    if connection_record.info['pid'] != pid:
        # Keep the parent's connection open: closing it here would close it for
        # the parent too.
        _inherited_connections.append(dbapi_connection)
        connection_record.connection = connection_proxy.connection = None
        raise sa_exc.DisconnectionError(
            f'Connection belongs to process {connection_record.info["pid"]}, '
            f'attempting to check it out in process {pid}.'
        )


_engine = None
_Session = None
_session_store = threading.local()
_inherited_connections = []
