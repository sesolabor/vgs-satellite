import logging
import threading
import time
from collections import defaultdict
from contextlib import contextmanager
from functools import wraps
from pathlib import Path

from alembic import command
from alembic.config import Config
from alembic.util.exc import CommandError
from sqlalchemy import create_engine
from sqlalchemy import event
from sqlalchemy import text
from sqlalchemy.engine.url import make_url
from sqlalchemy.orm import sessionmaker
from sqlalchemy.orm.session import Session

from .models import Base


class DBVersionMismatch(Exception):
    pass


class InvalidDBURL(Exception):
    pass


class DBInitLockTimeout(Exception):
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


def has_table(bind, name: str) -> bool:
    """Whether the table exists, found the way create_all() finds it.

    On Postgres that is anywhere on the search path, not only in its first
    schema. Startup and migrations must agree on this, or a migration skips a
    table that startup then treats as already created.
    """
    return bind.dialect.has_table(bind, name)


def init():
    alembic_cfg = Config()
    alembic_cfg.set_main_option(
        'script_location',
        str(Path(__file__).parent / 'migrations'),
    )
    with _init_lock():
        with _engine.connect() as connection:
            initialized = any(
                has_table(connection, table) for table in Base.metadata.tables
            )
        if initialized:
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

        # Rows an instance running an older version stored without a position
        with _engine.begin() as connection:
            for table in _POSITION_GROUPS:
                fill_missing_positions(connection, table)


def fill_missing_positions(bind, table: str, tiebreaker: str = 'id'):
    """Give the routes or filters stored without a position the next ones.

    Filters are numbered within their route. The rows keep the order the app
    shows them in: after the rows with a position, by creation time and then by
    the tiebreaker.
    """
    group = _POSITION_GROUPS[table]
    rows = bind.execute(
        f'SELECT {", ".join(group + ["id", "position"])} FROM {table} '
        f'ORDER BY {", ".join(group)}{", " if group else ""}'
        f'position IS NULL, position, created_at, {tiebreaker}'
    )
    next_positions = defaultdict(int)
    missing = []
    for *group_key, row_id, position in rows:
        group_key = tuple(group_key)
        if position is None:
            missing.append({'id': row_id, 'position': next_positions[group_key]})
            next_positions[group_key] += 1
        else:
            next_positions[group_key] = position + 1
    if missing:
        bind.execute(
            text(f'UPDATE {table} SET position = :position WHERE id = :id'), missing
        )


def lock_route_order(session: Session):
    """Let one Satellite at a time add a route to a Postgres DB.

    Holds until the session's transaction ends. Without it two instances can
    read the same last position and give two new routes the same one.
    """
    if _engine.url.get_backend_name() == 'postgresql':
        session.execute(
            _LOCK_SQL.format(
                function='pg_advisory_xact_lock', key=_ROUTE_ORDER_LOCK_KEY
            )
        )


@contextmanager
def _init_lock():
    """Let one Satellite at a time set up a Postgres DB.

    Instances that start together on one empty DB would otherwise all take it
    for a fresh DB and create its tables, and all but one would fail.
    """
    if _engine.url.get_backend_name() != 'postgresql':
        yield
        return
    # The lock is held by the session, not by a transaction. Autocommit keeps
    # the session out of a transaction, so the server does not end it for
    # sitting idle in one while the other steps run.
    connection = _engine.connect().execution_options(isolation_level='AUTOCOMMIT')
    with connection:
        _wait_for_init_lock(connection)
        try:
            yield
        finally:
            try:
                connection.execute(
                    _LOCK_SQL.format(function='pg_advisory_unlock', key=_INIT_LOCK_KEY)
                )
            except Exception as exc:
                # The server or the network may have closed the connection
                # while it sat idle. Closing it releases the lock too, and the
                # setup's own error, if any, is the one to report.
                logger.warning(
                    'Unable to release the DB startup lock (%s). '
                    'Closing its connection instead.',
                    type(exc).__name__,
                )
                connection.invalidate()


def _wait_for_init_lock(connection):
    try_lock = _LOCK_SQL.format(function='pg_try_advisory_lock', key=_INIT_LOCK_KEY)
    started = time.monotonic()
    attempt = 0
    while not connection.execute(try_lock).scalar():
        waited = time.monotonic() - started
        if waited >= INIT_LOCK_TIMEOUT:
            raise DBInitLockTimeout(
                'Another Satellite has been setting up the DB for over '
                f'{INIT_LOCK_TIMEOUT} seconds. Check that it is still running, '
                'or stop it, and start again.'
            )
        if attempt % _INIT_LOCK_LOG_EVERY == 0:
            logger.info(
                'Waiting for another Satellite to finish setting up the DB: '
                'it holds the DB startup lock. Waited %d of %d seconds.',
                waited,
                INIT_LOCK_TIMEOUT,
            )
        attempt += 1
        time.sleep(_INIT_LOCK_RETRY_SECONDS)


def update_model(model: Base, data: dict, exclude_fields=None):
    for name, value in data.items():
        exclude = exclude_fields and name in exclude_fields
        if not exclude and name in model.__table__.columns:
            setattr(model, name, value)


def _enable_sqlite_foreign_keys(dbapi_connection, connection_record):
    cursor = dbapi_connection.cursor()
    cursor.execute('PRAGMA foreign_keys=ON')
    cursor.close()


# Postgres advisory locks hold for a whole DB and are keyed by two numbers.
# The first is a fixed number unlikely to be used by anything else; the second
# is the schema new tables go to, so Satellites that keep their tables in
# different schemas of one DB do not wait for each other.
_LOCK_SQL = "SELECT {function}({key}, hashtext(coalesce(current_schema(), '')))"
_INIT_LOCK_KEY = 1518206977
_ROUTE_ORDER_LOCK_KEY = 1518206978

# How long a starting Satellite waits for another one to set up the DB.
INIT_LOCK_TIMEOUT = 300
_INIT_LOCK_RETRY_SECONDS = 1
_INIT_LOCK_LOG_EVERY = 30

# The columns rows are numbered within, for each table with positions.
_POSITION_GROUPS = {'rule_chains': [], 'rule_entries': ['route_id']}

logger = logging.getLogger()

_engine = None
_Session = None
_session_store = threading.local()
