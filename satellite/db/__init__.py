import threading
from functools import wraps
from pathlib import Path

from alembic import command
from alembic.config import Config
from alembic.util.exc import CommandError
from sqlalchemy import create_engine
from sqlalchemy import event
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
        except Exception:
            # The original error may contain the URL or its password.
            raise InvalidDBURL('Unable to parse the DB URL.') from None
    else:
        url = make_url(f'sqlite:///{db_path}')

    # Errors must not include query parameters: they hold sensitive values.
    if url.get_backend_name() == 'sqlite':
        _engine = create_engine(
            url,
            connect_args={'check_same_thread': False},
            hide_parameters=True,
        )
        event.listen(_engine, 'connect', _enable_sqlite_foreign_keys)
    else:
        _engine = create_engine(url, pool_pre_ping=True, hide_parameters=True)

    _Session = sessionmaker(bind=_engine)


def get_engine():
    return _engine


def get_session() -> Session:
    if not hasattr(_session_store, 'session'):
        _session_store.session = _Session()
    return _session_store.session


def end_transaction():
    """End the current thread's transaction, if it has one.

    Every thread keeps one session, and a session keeps its connection while a
    transaction is open, even one only reads started. Call this when a unit of
    work (an API request, a proxied request) is done: the connection goes back
    to the pool, releases its locks, and is checked by pool_pre_ping before it
    is used again, so a connection the DB dropped meanwhile is replaced.
    """
    session = getattr(_session_store, 'session', None)
    if session is None:
        return
    try:
        session.commit()
    except Exception:
        session.rollback()
        raise


def rollback_on_error(func):
    """Roll the current session back if the call fails.

    Otherwise a failed statement leaves the thread's session unusable for every
    later call.
    """

    @wraps(func)
    def wrapper(*args, **kwargs):
        try:
            return func(*args, **kwargs)
        except Exception:
            get_session().rollback()
            raise

    return wrapper


def init():
    alembic_cfg = Config()
    alembic_cfg.set_main_option(
        'script_location',
        str(Path(__file__).parent / 'migrations'),
    )
    # has_table() finds tables the way create_all() does, e.g. on the whole
    # Postgres search path.
    if any(_engine.has_table(table) for table in Base.metadata.tables):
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


_engine = None
_Session = None
_session_store = threading.local()
