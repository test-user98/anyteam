"""
Sync SQLAlchemy engine for Celery workers.

Engine is created lazily to avoid importing psycopg2 at module load time,
which would break tests that run without psycopg2 installed.
"""
from contextlib import contextmanager
from collections.abc import Generator

from sqlalchemy import create_engine
from sqlalchemy.orm import Session, sessionmaker

from app.config import settings

_sync_engine = None
_SyncSessionLocal = None


def _get_sync_engine():
    global _sync_engine
    if _sync_engine is None:
        _sync_engine = create_engine(
            settings.sync_database_url,
            pool_pre_ping=True,
            pool_size=5,
            max_overflow=10,
        )
    return _sync_engine


def _get_sync_session_factory():
    global _SyncSessionLocal
    if _SyncSessionLocal is None:
        _SyncSessionLocal = sessionmaker(
            bind=_get_sync_engine(),
            autoflush=False,
            autocommit=False,
        )
    return _SyncSessionLocal


@contextmanager
def get_sync_db() -> Generator[Session, None, None]:
    db = _get_sync_session_factory()()
    try:
        yield db
    except Exception:
        db.rollback()
        raise
    finally:
        db.close()
