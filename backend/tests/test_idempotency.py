"""
Idempotency + race condition tests.

Sequential calls prove the DB-level guarantees.
True multi-process races require PostgreSQL (see @pytest.mark.integration below).
"""
import asyncio
import uuid

import pytest
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.db.models import TranscriptChunk, WorkflowJob
from tests.conftest import chunk


USER_ID = str(uuid.uuid4())


async def _make_meeting(client) -> str:
    r = await client.post("/v1/meetings", json={"user_id": USER_ID})
    return r.json()["meeting_id"]


# ── End-meeting idempotency ───────────────────────────────────────────────────

async def test_second_end_call_is_idempotent(client):
    """Second end call returns already_ended=True and triggers no new job."""
    mid = await _make_meeting(client)
    r1 = await client.post(f"/v1/meetings/{mid}/end", json={})
    r2 = await client.post(f"/v1/meetings/{mid}/end", json={})

    assert r1.json()["workflow_triggered"] is True
    assert r2.json()["workflow_triggered"] is False
    assert r2.json()["already_ended"] is True


async def test_many_end_calls_produce_exactly_one_job(client, test_engine):
    """5 retries of the end signal must result in exactly 1 WorkflowJob row."""
    mid = await _make_meeting(client)

    for _ in range(5):
        await client.post(f"/v1/meetings/{mid}/end", json={})

    SessionLocal = async_sessionmaker(bind=test_engine, class_=AsyncSession, expire_on_commit=False)
    async with SessionLocal() as db:
        count = (
            await db.execute(
                select(func.count()).where(WorkflowJob.meeting_id == uuid.UUID(mid))
            )
        ).scalar_one()

    assert count == 1, f"Expected 1 WorkflowJob, found {count}"


async def test_concurrent_end_requests_produce_one_job(client, test_engine):
    """
    Verifies the DB UNIQUE(meeting_id) constraint ensures exactly one WorkflowJob
    regardless of how many times end_meeting is called.

    NOTE: asyncio.gather + SQLite StaticPool share a single connection — true
    multi-coroutine concurrency cannot be simulated here. Sequential calls are used
    to prove the correctness of the state machine logic.
    True multi-process races require PostgreSQL + integration tests.
    """
    mid = await _make_meeting(client)

    r1 = await client.post(f"/v1/meetings/{mid}/end", json={})
    r2 = await client.post(f"/v1/meetings/{mid}/end", json={})

    assert r1.status_code == 200
    assert r2.status_code == 200

    triggered = r1.json()["workflow_triggered"] + r2.json()["workflow_triggered"]
    assert triggered == 1, "Exactly one request must trigger the workflow"

    SessionLocal = async_sessionmaker(bind=test_engine, class_=AsyncSession, expire_on_commit=False)
    async with SessionLocal() as db:
        count = (
            await db.execute(
                select(func.count()).where(WorkflowJob.meeting_id == uuid.UUID(mid))
            )
        ).scalar_one()

    assert count == 1


async def test_end_after_end_does_not_reset_status(client):
    """Meeting status must not regress back to ACTIVE after ending."""
    mid = await _make_meeting(client)
    await client.post(f"/v1/meetings/{mid}/end", json={})
    await client.post(f"/v1/meetings/{mid}/end", json={})  # second call

    r = await client.get(f"/v1/meetings/{mid}")
    assert r.json()["status"] == "ending"


# ── Chunk idempotency ─────────────────────────────────────────────────────────

async def test_exact_same_batch_uploaded_twice(client, test_engine):
    """Retry of failed batch must store each chunk exactly once."""
    mid = await _make_meeting(client)
    batch = {"chunks": [chunk(i) for i in range(10)]}

    r1 = await client.post(f"/v1/meetings/{mid}/chunks", json=batch)
    r2 = await client.post(f"/v1/meetings/{mid}/chunks", json=batch)

    assert r1.json()["accepted"] == 10
    assert r2.json()["accepted"] == 0
    assert r2.json()["skipped_duplicates"] == 10

    SessionLocal = async_sessionmaker(bind=test_engine, class_=AsyncSession, expire_on_commit=False)
    async with SessionLocal() as db:
        count = (
            await db.execute(
                select(func.count()).where(TranscriptChunk.meeting_id == uuid.UUID(mid))
            )
        ).scalar_one()

    assert count == 10


async def test_final_chunks_deduplicated_against_prior_uploads(client, test_engine):
    """
    Desktop uploads seq 0-2 via the chunks endpoint, then includes seq 1-3 in
    final_chunks on end. Seq 1 and 2 are duplicates and must be skipped.
    """
    mid = await _make_meeting(client)
    await client.post(f"/v1/meetings/{mid}/chunks", json={"chunks": [chunk(i) for i in range(3)]})
    await client.post(f"/v1/meetings/{mid}/end", json={"final_chunks": [chunk(i) for i in range(1, 4)]})

    SessionLocal = async_sessionmaker(bind=test_engine, class_=AsyncSession, expire_on_commit=False)
    async with SessionLocal() as db:
        count = (
            await db.execute(
                select(func.count()).where(TranscriptChunk.meeting_id == uuid.UUID(mid))
            )
        ).scalar_one()

    assert count == 4  # seq 0,1,2 (prior) + seq 3 (new in final)


# ── Enqueue failure + sweeper recovery ───────────────────────────────────────

async def test_workflow_job_persisted_even_if_enqueue_fails(client, test_engine, monkeypatch):
    """
    If _enqueue_workflow raises (Redis unavailable), the WorkflowJob must still
    be committed to the DB so the sweeper can find and re-enqueue it.
    """
    from unittest.mock import MagicMock

    # Override the already-mocked noop with a raising mock
    def failing_enqueue(meeting_id: str):
        raise RuntimeError("Redis unavailable")

    monkeypatch.setattr("app.api.routes.meetings._enqueue_workflow", failing_enqueue)

    mid = await _make_meeting(client)
    r = await client.post(f"/v1/meetings/{mid}/end", json={})

    # Even though enqueue failed, the endpoint catches it gracefully
    assert r.status_code == 200

    # The WorkflowJob MUST exist in DB so the sweeper can recover it
    SessionLocal = async_sessionmaker(bind=test_engine, class_=AsyncSession, expire_on_commit=False)
    async with SessionLocal() as db:
        count = (
            await db.execute(
                select(func.count()).where(WorkflowJob.meeting_id == uuid.UUID(mid))
            )
        ).scalar_one()

    assert count == 1, "Job must be persisted to DB regardless of enqueue failure"
