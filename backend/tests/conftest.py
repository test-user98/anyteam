"""
Test configuration. Uses SQLite + StaticPool (in-memory) so tests need no
external services. Celery dispatch and app startup are both patched out.
"""
import uuid
from datetime import datetime, timezone
from contextlib import asynccontextmanager
from unittest.mock import MagicMock

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

from app.db.models import Base
from app.db.session import get_async_db
from app.main import app

TEST_DATABASE_URL = "sqlite+aiosqlite:///:memory:"


@pytest.fixture
async def test_engine():
    engine = create_async_engine(
        TEST_DATABASE_URL,
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    yield engine
    await engine.dispose()


@pytest.fixture
async def client(test_engine, monkeypatch):
    # Replace lifespan so startup never touches PostgreSQL
    @asynccontextmanager
    async def test_lifespan(application):
        async with test_engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        yield

    monkeypatch.setattr("app.main.lifespan", test_lifespan)
    # Re-apply lifespan to the already-created app instance
    app.router.lifespan_context = test_lifespan

    # Celery never touches Redis in unit tests
    monkeypatch.setattr("app.api.routes.meetings._enqueue_workflow", MagicMock())

    SessionLocal = async_sessionmaker(
        bind=test_engine,
        class_=AsyncSession,
        expire_on_commit=False,
        autoflush=False,
    )

    async def override_get_db():
        async with SessionLocal() as session:
            yield session

    app.dependency_overrides[get_async_db] = override_get_db

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        yield ac

    app.dependency_overrides.clear()


@pytest.fixture
def user_id() -> str:
    return str(uuid.uuid4())


def ts() -> str:
    return datetime.now(timezone.utc).isoformat()


def chunk(seq_no: int, text: str = "Some transcript text") -> dict:
    return {"sequence_no": seq_no, "text": text, "recorded_at": ts()}
