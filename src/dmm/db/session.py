from functools import wraps
from inspect import iscoroutinefunction, signature
import logging
import os
import time

from sqlalchemy.exc import OperationalError
from sqlmodel import create_engine, Session

from dmm.core.config import config_get

_ENGINE = None

# ---------------------------------------------------------------------------
# Deadlock retry configuration
# Deadlocks are transient: PostgreSQL detects a circular lock wait and rolls
# back one of the two competing transactions. A brief exponential backoff is
# enough for the winning transaction to commit and release its locks before we
# retry. SQLite does not produce DeadlockDetected (it uses a simpler busy-
# timeout mechanism) so retries are intentionally PostgreSQL-only.
# ---------------------------------------------------------------------------
_DEADLOCK_RETRIES = 5
_DEADLOCK_BACKOFF_BASE = 0.1  # seconds; doubles each attempt: 0.1, 0.2, 0.4, 0.8, 1.6

def _is_deadlock(exc) -> bool:
    """Return True if exc is a PostgreSQL DeadlockDetected wrapped by SQLAlchemy."""
    if not isinstance(exc, OperationalError):
        return False
    cause = getattr(exc, "__cause__", None)
    return cause is not None and type(cause).__name__ == "DeadlockDetected"

def _drop_inherited_pool():
    # The frontend is forked after the site refresh has already pooled a
    # connection, so without this both processes check out the same Postgres
    # socket and read each other's replies. close=False leaves the parent's
    # connections open; the child just starts with an empty pool.
    if _ENGINE is not None:
        _ENGINE.dispose(close=False)

os.register_at_fork(after_in_child=_drop_inherited_pool)

def get_engine():
    global _ENGINE
    if not _ENGINE:
        db_type = config_get("db", "db_type", default="postgresql")
        if db_type in ("postgresql", "postgres"):
            username = config_get("db", "username", default="dmm")
            password = config_get("db", "password", default="dmm")
            host = config_get("db", "db_host", default="localhost")
            port = config_get("db", "db_port", default="5432")
            db_name = config_get("db", "db_name", default="dmm")
            _ENGINE = create_engine(
                f"postgresql+psycopg2://{username}:{password}@{host}:{port}/{db_name}",
                    pool_size=20,
                    max_overflow=10,
                    pool_timeout=30,
                    pool_recycle=3600,
                    pool_pre_ping=True
            )
        elif db_type == "sqlite":
            db_file = config_get("db", "db_file", default="dmm.db")
            _ENGINE = create_engine(
                f"sqlite:///{db_file}"
            )
        else:
            raise ValueError(f"Unknown database type: {db_type}, supported types are 'postgresql' and 'sqlite'")
    if _ENGINE is None:
        raise RuntimeError("Database engine initialization failed")
    return _ENGINE

def get_session():
    get_engine()
    return Session(_ENGINE)

def databased(function):
    """Decorator that injects a managed DB session and commits on success.

    When the decorated function raises a PostgreSQL DeadlockDetected error the
    entire transaction is retried up to _DEADLOCK_RETRIES times with
    exponential backoff. All other exceptions are re-raised immediately after
    a rollback, identical to the pre-retry behaviour.

    If a session is already supplied by the caller (e.g. a nested call) the
    decorator is a no-op: session lifecycle is the caller's responsibility.
    """
    if iscoroutinefunction(function):
        @wraps(function)
        async def new_funct(*args, **kwargs):
            if not kwargs.get('session'):
                with get_session() as session:
                    for attempt in range(_DEADLOCK_RETRIES):
                        try:
                            call_kwargs = kwargs.copy()
                            call_kwargs['session'] = session
                            result = await function(*args, **call_kwargs)
                            session.commit()
                            break  # success — exit retry loop
                        except OperationalError as e:
                            session.rollback()
                            if _is_deadlock(e) and attempt < _DEADLOCK_RETRIES - 1:
                                delay = _DEADLOCK_BACKOFF_BASE * (2 ** attempt)
                                logging.warning(
                                    f"Deadlock in {function.__name__} "
                                    f"(attempt {attempt + 1}/{_DEADLOCK_RETRIES}), "
                                    f"retrying in {delay:.1f}s"
                                )
                                time.sleep(delay)
                            else:
                                logging.error(f"Database error in {function.__name__}: {e}")
                                raise
                        except Exception as e:
                            session.rollback()
                            logging.error(f"Database error in {function.__name__}: {e}")
                            raise
            else:
                result = await function(*args, **kwargs)
            return result
    else:
        @wraps(function)
        def new_funct(*args, **kwargs):
            if not kwargs.get('session'):
                with get_session() as session:
                    for attempt in range(_DEADLOCK_RETRIES):
                        try:
                            call_kwargs = kwargs.copy()
                            call_kwargs['session'] = session
                            result = function(*args, **call_kwargs)
                            session.commit()
                            break  # success — exit retry loop
                        except OperationalError as e:
                            session.rollback()
                            if _is_deadlock(e) and attempt < _DEADLOCK_RETRIES - 1:
                                delay = _DEADLOCK_BACKOFF_BASE * (2 ** attempt)
                                logging.warning(
                                    f"Deadlock in {function.__name__} "
                                    f"(attempt {attempt + 1}/{_DEADLOCK_RETRIES}), "
                                    f"retrying in {delay:.1f}s"
                                )
                                time.sleep(delay)
                            else:
                                logging.error(f"Database error in {function.__name__}: {e}")
                                raise
                        except Exception as e:
                            session.rollback()
                            logging.error(f"Database error in {function.__name__}: {e}")
                            raise
            else:
                result = function(*args, **kwargs)
            return result

    sig = signature(function)
    new_funct.__signature__ = sig.replace(
        parameters=[p for p in sig.parameters.values() if p.name != "session"]
    )
    return new_funct