"""
Happy path + edge case API tests.
All tests run against in-memory SQLite with no external services.
"""
import uuid
from datetime import datetime, timezone

import pytest

from tests.conftest import chunk, ts


USER_ID = str(uuid.uuid4())


# ── Create meeting ────────────────────────────────────────────────────────────

async def test_create_meeting(client):
    r = await client.post("/v1/meetings", json={"user_id": USER_ID, "title": "Q3 Kickoff"})
    assert r.status_code == 201
    d = r.json()
    assert d["status"] == "active"
    assert d["title"] == "Q3 Kickoff"
    assert d["user_id"] == USER_ID
    assert "meeting_id" in d


async def test_create_meeting_no_title(client):
    r = await client.post("/v1/meetings", json={"user_id": USER_ID})
    assert r.status_code == 201
    assert r.json()["title"] is None


async def test_create_meeting_missing_user_id(client):
    r = await client.post("/v1/meetings", json={"title": "No user"})
    assert r.status_code == 422


# ── Upload chunks ─────────────────────────────────────────────────────────────

async def test_upload_chunks_accepted(client):
    mid = (await client.post("/v1/meetings", json={"user_id": USER_ID})).json()["meeting_id"]
    r = await client.post(
        f"/v1/meetings/{mid}/chunks",
        json={"chunks": [chunk(0), chunk(1), chunk(2)]},
    )
    assert r.status_code == 200
    assert r.json()["accepted"] == 3
    assert r.json()["skipped_duplicates"] == 0


async def test_upload_chunks_deduplicates_same_seq_no(client):
    """Two chunks with the same sequence_no in one batch — second is silently dropped."""
    mid = (await client.post("/v1/meetings", json={"user_id": USER_ID})).json()["meeting_id"]
    r = await client.post(
        f"/v1/meetings/{mid}/chunks",
        json={"chunks": [chunk(0), chunk(0), chunk(1)]},
    )
    assert r.status_code == 200
    assert r.json()["accepted"] == 2
    assert r.json()["skipped_duplicates"] == 1


async def test_upload_chunks_retry_same_batch_is_idempotent(client):
    """Desktop retrying a failed upload must not corrupt data."""
    mid = (await client.post("/v1/meetings", json={"user_id": USER_ID})).json()["meeting_id"]
    batch = {"chunks": [chunk(i) for i in range(5)]}

    r1 = await client.post(f"/v1/meetings/{mid}/chunks", json=batch)
    r2 = await client.post(f"/v1/meetings/{mid}/chunks", json=batch)  # retry

    assert r1.json()["accepted"] == 5
    assert r2.json()["accepted"] == 0
    assert r2.json()["skipped_duplicates"] == 5


async def test_upload_chunks_partial_overlap_retry(client):
    """Batch 1: seq 0-4. Batch 2: seq 3-7. Overlap 3,4 silently skipped."""
    mid = (await client.post("/v1/meetings", json={"user_id": USER_ID})).json()["meeting_id"]

    await client.post(f"/v1/meetings/{mid}/chunks", json={"chunks": [chunk(i) for i in range(5)]})
    r = await client.post(f"/v1/meetings/{mid}/chunks", json={"chunks": [chunk(i) for i in range(3, 8)]})

    assert r.json()["accepted"] == 3       # seq 5, 6, 7 are new
    assert r.json()["skipped_duplicates"] == 2  # seq 3, 4 already exist


async def test_upload_chunks_to_unknown_meeting_is_404(client):
    r = await client.post(
        f"/v1/meetings/{uuid.uuid4()}/chunks",
        json={"chunks": [chunk(0)]},
    )
    assert r.status_code == 404


async def test_upload_empty_chunks_list_fails_validation(client):
    mid = (await client.post("/v1/meetings", json={"user_id": USER_ID})).json()["meeting_id"]
    r = await client.post(f"/v1/meetings/{mid}/chunks", json={"chunks": []})
    assert r.status_code == 422


# ── End meeting ───────────────────────────────────────────────────────────────

async def test_end_meeting_triggers_workflow(client):
    mid = (await client.post("/v1/meetings", json={"user_id": USER_ID})).json()["meeting_id"]
    r = await client.post(f"/v1/meetings/{mid}/end", json={})

    assert r.status_code == 200
    d = r.json()
    assert d["status"] == "ending"
    assert d["workflow_triggered"] is True
    assert d["already_ended"] is False


async def test_end_meeting_with_final_chunks_persists_them(client):
    """
    Final chunks are uploaded atomically with the end signal — prevents
    lost transcript if the desktop crashes between last batch and end call.
    """
    mid = (await client.post("/v1/meetings", json={"user_id": USER_ID})).json()["meeting_id"]
    final = [chunk(0), chunk(1), chunk(2)]
    await client.post(f"/v1/meetings/{mid}/end", json={"final_chunks": final})

    status = (await client.get(f"/v1/meetings/{mid}")).json()
    assert status["chunk_count"] == 3


async def test_end_meeting_with_final_and_prior_chunks(client):
    """Prior chunks + final_chunks together = correct total, no duplicates."""
    mid = (await client.post("/v1/meetings", json={"user_id": USER_ID})).json()["meeting_id"]

    await client.post(f"/v1/meetings/{mid}/chunks", json={"chunks": [chunk(i) for i in range(3)]})
    await client.post(f"/v1/meetings/{mid}/end", json={"final_chunks": [chunk(3), chunk(4)]})

    status = (await client.get(f"/v1/meetings/{mid}")).json()
    assert status["chunk_count"] == 5


async def test_end_meeting_unknown_returns_404(client):
    r = await client.post(f"/v1/meetings/{uuid.uuid4()}/end", json={})
    assert r.status_code == 404


# ── Meeting status ────────────────────────────────────────────────────────────

async def test_get_meeting_status_with_chunks(client):
    mid = (await client.post("/v1/meetings", json={"user_id": USER_ID})).json()["meeting_id"]
    await client.post(f"/v1/meetings/{mid}/chunks", json={"chunks": [chunk(i) for i in range(7)]})

    r = await client.get(f"/v1/meetings/{mid}")
    assert r.status_code == 200
    d = r.json()
    assert d["chunk_count"] == 7
    assert d["status"] == "active"
    assert d["result_ready"] is False


async def test_get_meeting_status_unknown_is_404(client):
    r = await client.get(f"/v1/meetings/{uuid.uuid4()}")
    assert r.status_code == 404


# ── Meeting result ────────────────────────────────────────────────────────────

async def test_get_result_not_ready_returns_404(client):
    mid = (await client.post("/v1/meetings", json={"user_id": USER_ID})).json()["meeting_id"]
    r = await client.get(f"/v1/meetings/{mid}/result")
    assert r.status_code == 404
    assert "not ready" in r.json()["detail"].lower()


async def test_get_result_for_unknown_meeting_returns_404(client):
    r = await client.get(f"/v1/meetings/{uuid.uuid4()}/result")
    assert r.status_code == 404
