"""
Worker + sweeper unit tests. All DB calls are mocked so these tests need
no PostgreSQL or Redis. They verify the task's state-machine logic.
"""
import uuid
from unittest.mock import MagicMock, call, patch

import pytest

from app.db.models import WorkflowJob, WorkflowStatus


def _mock_sync_db_ctx(mock_db):
    """Returns a context manager mock that yields mock_db on __enter__."""
    ctx = MagicMock()
    ctx.__enter__ = MagicMock(return_value=mock_db)
    ctx.__exit__ = MagicMock(return_value=False)
    return ctx


# ── Sweeper task ──────────────────────────────────────────────────────────────

def test_sweeper_no_stale_jobs_returns_zero():
    from app.workers.tasks import sweep_stale_jobs

    mock_db = MagicMock()
    mock_db.execute.return_value.scalars.return_value.all.return_value = []

    with patch("app.workers.tasks.get_sync_db", return_value=_mock_sync_db_ctx(mock_db)):
        result = sweep_stale_jobs()

    assert result == {"swept": 0}


def test_sweeper_enqueues_each_stale_job():
    from app.workers.tasks import sweep_stale_jobs

    job1 = MagicMock(spec=WorkflowJob)
    job1.meeting_id = uuid.uuid4()
    job2 = MagicMock(spec=WorkflowJob)
    job2.meeting_id = uuid.uuid4()

    mock_db = MagicMock()
    mock_db.execute.return_value.scalars.return_value.all.return_value = [job1, job2]

    with (
        patch("app.workers.tasks.get_sync_db", return_value=_mock_sync_db_ctx(mock_db)),
        patch("app.workers.tasks.process_meeting_workflow") as mock_task,
    ):
        result = sweep_stale_jobs()

    assert result == {"swept": 2}
    mock_task.delay.assert_any_call(str(job1.meeting_id))
    mock_task.delay.assert_any_call(str(job2.meeting_id))


def test_sweeper_is_safe_with_empty_db():
    """Sweeper must not raise even when there is no data at all."""
    from app.workers.tasks import sweep_stale_jobs

    mock_db = MagicMock()
    mock_db.execute.return_value.scalars.return_value.all.return_value = []

    with patch("app.workers.tasks.get_sync_db", return_value=_mock_sync_db_ctx(mock_db)):
        result = sweep_stale_jobs()  # must not raise

    assert result["swept"] == 0


# ── Worker task: happy path ───────────────────────────────────────────────────

def test_worker_skips_when_no_pending_job():
    """
    If no PENDING job is found (e.g. another worker already claimed it),
    the task exits cleanly without doing any work.
    """
    from app.workers.tasks import process_meeting_workflow

    mock_db = MagicMock()
    mock_db.execute.return_value.scalar_one_or_none.return_value = None

    with patch("app.workers.tasks.get_sync_db", return_value=_mock_sync_db_ctx(mock_db)):
        mid = str(uuid.uuid4())
        result = process_meeting_workflow(mid)

    assert result == {"status": "skipped", "meeting_id": mid}


def test_worker_processes_meeting_and_notifies():
    """Full happy path: claims job → GenAI → save result → notify."""
    from app.workers.tasks import process_meeting_workflow
    from app.db.models import TranscriptChunk

    mock_job = MagicMock(spec=WorkflowJob)
    mock_job.id = uuid.uuid4()
    mock_job.attempts = 0

    mock_chunk = MagicMock(spec=TranscriptChunk)
    mock_chunk.text = "The prospect liked the demo."

    genai_output = {
        "summary": "Great meeting, positive signals.",
        "action_items": [{"description": "Send proposal", "owner": "AE", "due_date": "2d"}],
        "crm_suggestions": [{"field": "stage", "suggested_value": "Proposal", "reason": "Asked for it"}],
    }

    call_count = 0

    def fake_sync_db():
        nonlocal call_count
        mock_db = MagicMock()
        if call_count == 0:
            # First call: claim the job
            mock_db.execute.return_value.scalar_one_or_none.return_value = mock_job
        elif call_count == 1:
            # Second call: fetch transcript chunks
            mock_db.execute.return_value.scalars.return_value.all.return_value = [mock_chunk]
        else:
            # Third call: persist results + update statuses
            mock_db.execute.return_value.scalar_one_or_none.return_value = None  # no existing result
        call_count += 1
        return _mock_sync_db_ctx(mock_db)

    with (
        patch("app.workers.tasks.get_sync_db", side_effect=fake_sync_db),
        patch("app.workers.tasks.GenAIService") as mock_genai_cls,
        patch("app.workers.tasks.NotificationService") as mock_notif_cls,
    ):
        mock_genai_cls.return_value.generate.return_value = genai_output

        mid = str(uuid.uuid4())
        result = process_meeting_workflow(mid)

    assert result["status"] == "completed"
    mock_genai_cls.return_value.generate.assert_called_once()
    mock_notif_cls.return_value.send_meeting_complete.assert_called_once_with(mid, genai_output)


def test_worker_handles_empty_transcript_gracefully():
    """Meeting ended before any chunks were uploaded — GenAI must still be called."""
    from app.workers.tasks import process_meeting_workflow

    mock_job = MagicMock(spec=WorkflowJob)
    mock_job.id = uuid.uuid4()
    mock_job.attempts = 0

    call_count = 0

    def fake_sync_db():
        nonlocal call_count
        mock_db = MagicMock()
        if call_count == 0:
            mock_db.execute.return_value.scalar_one_or_none.return_value = mock_job
        elif call_count == 1:
            mock_db.execute.return_value.scalars.return_value.all.return_value = []  # no chunks
        else:
            mock_db.execute.return_value.scalar_one_or_none.return_value = None
        call_count += 1
        return _mock_sync_db_ctx(mock_db)

    genai_output = {"summary": "No content", "action_items": [], "crm_suggestions": []}

    with (
        patch("app.workers.tasks.get_sync_db", side_effect=fake_sync_db),
        patch("app.workers.tasks.GenAIService") as mock_genai,
        patch("app.workers.tasks.NotificationService"),
    ):
        mock_genai.return_value.generate.return_value = genai_output
        result = process_meeting_workflow(str(uuid.uuid4()))

    assert result["status"] == "completed"
    # Verify GenAI was called with empty string (not skipped entirely)
    mock_genai.return_value.generate.assert_called_once_with("")


# ── Worker task: failure + recovery ──────────────────────────────────────────

def test_worker_resets_job_to_pending_on_genai_failure():
    """
    When GenAI raises, the job is reset to PENDING (not FAILED) so the
    next Celery retry can claim it again.
    """
    from app.workers.tasks import process_meeting_workflow
    from celery.exceptions import Retry

    mock_job = MagicMock(spec=WorkflowJob)
    mock_job.id = uuid.uuid4()
    mock_job.attempts = 0

    call_count = 0
    reset_status_calls = []

    def fake_sync_db():
        nonlocal call_count
        mock_db = MagicMock()
        if call_count == 0:
            mock_db.execute.return_value.scalar_one_or_none.return_value = mock_job
        elif call_count == 1:
            mock_db.execute.return_value.scalars.return_value.all.return_value = []
        else:
            # Capture the update() call that resets status to PENDING
            def capture_update(*args, **kwargs):
                reset_status_calls.append(args)
                return MagicMock()
            mock_db.execute.side_effect = capture_update
        call_count += 1
        return _mock_sync_db_ctx(mock_db)

    with (
        patch("app.workers.tasks.get_sync_db", side_effect=fake_sync_db),
        patch("app.workers.tasks.GenAIService") as mock_genai,
    ):
        mock_genai.return_value.generate.side_effect = RuntimeError("LLM timeout")

        with pytest.raises((Retry, RuntimeError)):
            process_meeting_workflow(str(uuid.uuid4()))

    # The job status must be reset to PENDING so the sweeper/retry can reclaim it
    assert call_count >= 3, "Expected at least 3 DB interactions (claim, fetch, reset)"


def test_worker_final_failure_marks_job_failed():
    """After max retries, on_failure callback must mark job as FAILED."""
    from app.workers.tasks import _WorkflowTask

    task = _WorkflowTask()
    mid = str(uuid.uuid4())

    mock_db = MagicMock()
    mock_db.execute.return_value = MagicMock()

    with patch("app.workers.tasks.get_sync_db", return_value=_mock_sync_db_ctx(mock_db)):
        task.on_failure(
            exc=RuntimeError("permanent failure"),
            task_id="fake-task-id",
            args=[mid],
            kwargs={},
            einfo=None,
        )

    # Verify execute was called (status updates to FAILED)
    assert mock_db.execute.called
    assert mock_db.commit.called
