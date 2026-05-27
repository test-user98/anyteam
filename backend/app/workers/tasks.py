"""
Post-meeting workflow Celery tasks.

Guarantees:
1. Exactly-once execution — WorkflowJob.UNIQUE(meeting_id) + FOR UPDATE SKIP LOCKED.
2. Idempotent — task re-checks job status before doing work; safe to call N times.
3. Retry resilience — GenAI retries internally (GenAIService); Celery handles outer task retries.
4. Grace period — task is enqueued with countdown=WORKFLOW_GRACE_PERIOD_SECONDS so
   the desktop has time to flush buffered Whisper chunks before processing begins.
5. Sweeper safety net — sweep_stale_jobs re-enqueues any PENDING jobs whose initial
   enqueue failed (Redis blip). Source of truth is always the DB, not the queue.
6. Failure visibility — on_failure callback marks job FAILED, updates meeting status,
   and fires a notification so ops/the user can act.
"""
import logging
import time
import uuid
from datetime import datetime, timedelta, timezone

from celery import Task
from sqlalchemy import select, update

from app.config import settings
from app.db.models import Meeting, MeetingResult, MeetingStatus, TranscriptChunk, WorkflowJob, WorkflowStatus
from app.db.sync_session import get_sync_db
from app.services.genai import GenAIError, GenAIService
from app.services.notification import NotificationService
from app.workers.celery_app import celery_app

logger = logging.getLogger(__name__)


class _WorkflowTask(Task):
    """
    Base task class. on_failure fires when all Celery retries are exhausted,
    permanently marking the job FAILED and firing a failure notification.
    """

    def on_failure(self, exc, task_id, args, kwargs, einfo):
        meeting_id: str = (args[0] if args else kwargs.get("meeting_id")) or ""
        if not meeting_id:
            return

        logger.error(
            "workflow_permanent_failure meeting_id=%s task_id=%s error=%s",
            meeting_id, task_id, exc,
        )
        try:
            with get_sync_db() as db:
                db.execute(
                    update(WorkflowJob)
                    .where(WorkflowJob.meeting_id == uuid.UUID(meeting_id))
                    .values(status=WorkflowStatus.FAILED, last_error=str(exc)[:500])
                )
                db.execute(
                    update(Meeting)
                    .where(Meeting.id == uuid.UUID(meeting_id))
                    .values(status=MeetingStatus.FAILED)
                )
                db.commit()
        except Exception as db_exc:
            logger.error("on_failure_db_update_error meeting_id=%s error=%s", meeting_id, db_exc)

        try:
            job = _get_job_attempts(meeting_id)
            NotificationService().send_meeting_failed(
                meeting_id=meeting_id,
                error=str(exc),
                attempts=job,
            )
        except Exception as notif_exc:
            logger.error("on_failure_notification_error meeting_id=%s error=%s", meeting_id, notif_exc)


def _get_job_attempts(meeting_id: str) -> int:
    try:
        with get_sync_db() as db:
            job = db.execute(
                select(WorkflowJob).where(WorkflowJob.meeting_id == uuid.UUID(meeting_id))
            ).scalar_one_or_none()
            return job.attempts if job else 0
    except Exception:
        return 0


@celery_app.task(
    base=_WorkflowTask,
    bind=True,
    name="app.workers.tasks.process_meeting_workflow",
    max_retries=settings.workflow_max_retries,
    queue="default",
)
def process_meeting_workflow(self: Task, meeting_id: str) -> dict:
    """
    Post-meeting workflow: fetch transcript → GenAI → save results → notify.

    Grace period: This task is enqueued with countdown=WORKFLOW_GRACE_PERIOD_SECONDS
    (set by the API on end_meeting). This means even though it arrives in the queue
    immediately, it does not execute until the grace period elapses. During that
    window the desktop can still upload buffered Whisper chunks.

    Idempotency: FOR UPDATE SKIP LOCKED means at most one worker processes a given
    meeting at a time. If no PENDING job is found, the task exits cleanly.
    """
    meeting_uuid = uuid.UUID(meeting_id)
    start_time = time.monotonic()

    # ── 1. Claim the job (FOR UPDATE SKIP LOCKED = no two workers race) ──────
    with get_sync_db() as db:
        job = db.execute(
            select(WorkflowJob)
            .where(WorkflowJob.meeting_id == meeting_uuid)
            .where(WorkflowJob.status == WorkflowStatus.PENDING)
            .with_for_update(skip_locked=True)
        ).scalar_one_or_none()

        if job is None:
            logger.info("workflow_skip meeting_id=%s reason=no_pending_job", meeting_id)
            return {"status": "skipped", "meeting_id": meeting_id}

        job.status = WorkflowStatus.PROCESSING
        job.started_at = datetime.now(timezone.utc)
        job.attempts += 1
        job_id = job.id
        attempt = job.attempts
        db.commit()

    logger.info("workflow_start meeting_id=%s attempt=%d", meeting_id, attempt)

    try:
        # ── 2. Fetch transcript ───────────────────────────────────────────────
        with get_sync_db() as db:
            chunks = db.execute(
                select(TranscriptChunk)
                .where(TranscriptChunk.meeting_id == meeting_uuid)
                .order_by(TranscriptChunk.sequence_no)
            ).scalars().all()

        if not chunks:
            logger.warning("workflow_empty_transcript meeting_id=%s", meeting_id)

        full_transcript = "\n".join(c.text for c in chunks)
        chunk_count = len(chunks)

        # Log sequence gaps so ops can spot missing chunks
        if chunks:
            seq_numbers = {c.sequence_no for c in chunks}
            expected = set(range(min(seq_numbers), max(seq_numbers) + 1))
            gaps = sorted(expected - seq_numbers)
            if gaps:
                logger.warning(
                    "workflow_sequence_gaps meeting_id=%s chunk_count=%d gaps=%s",
                    meeting_id, chunk_count, gaps,
                )

        logger.info("workflow_transcript_ready meeting_id=%s chunk_count=%d", meeting_id, chunk_count)

        # ── 3. GenAI (retries handled inside GenAIService) ────────────────────
        genai_result = GenAIService().generate(full_transcript)

        # ── 4. Persist results (upsert — safe on retry) ───────────────────────
        with get_sync_db() as db:
            existing = db.execute(
                select(MeetingResult).where(MeetingResult.meeting_id == meeting_uuid)
            ).scalar_one_or_none()

            if existing:
                existing.summary = genai_result["summary"]
                existing.action_items = genai_result["action_items"]
                existing.crm_suggestions = genai_result["crm_suggestions"]
                existing.generated_at = datetime.now(timezone.utc)
            else:
                db.add(MeetingResult(
                    meeting_id=meeting_uuid,
                    summary=genai_result["summary"],
                    action_items=genai_result["action_items"],
                    crm_suggestions=genai_result["crm_suggestions"],
                ))

            db.execute(
                update(WorkflowJob)
                .where(WorkflowJob.id == job_id)
                .values(status=WorkflowStatus.COMPLETED, completed_at=datetime.now(timezone.utc))
            )
            db.execute(
                update(Meeting)
                .where(Meeting.id == meeting_uuid)
                .values(status=MeetingStatus.COMPLETED)
            )
            db.commit()

        # ── 5. Notify ─────────────────────────────────────────────────────────
        NotificationService().send_meeting_complete(meeting_id, genai_result)

        elapsed = time.monotonic() - start_time
        logger.info(
            "workflow_complete meeting_id=%s attempt=%d chunk_count=%d elapsed_seconds=%.1f",
            meeting_id, attempt, chunk_count, elapsed,
        )
        return {"status": "completed", "meeting_id": meeting_id}

    except GenAIError as exc:
        # GenAI exhausted its own internal retries — now Celery retries the whole task
        logger.error(
            "workflow_genai_exhausted meeting_id=%s attempt=%d/%d error=%s",
            meeting_id, attempt, settings.workflow_max_retries, exc,
        )
        _reset_job_to_pending(job_id, str(exc))
        countdown = settings.genai_retry_base_delay_seconds * (2 ** self.request.retries)
        raise self.retry(exc=exc, countdown=countdown)

    except Exception as exc:
        logger.error(
            "workflow_unexpected_error meeting_id=%s attempt=%d error=%s",
            meeting_id, attempt, exc, exc_info=True,
        )
        _reset_job_to_pending(job_id, str(exc))
        countdown = settings.genai_retry_base_delay_seconds * (2 ** self.request.retries)
        raise self.retry(exc=exc, countdown=countdown)


def _reset_job_to_pending(job_id: uuid.UUID, error: str) -> None:
    """Reset job to PENDING after a retryable failure so the next attempt can claim it."""
    try:
        with get_sync_db() as db:
            db.execute(
                update(WorkflowJob)
                .where(WorkflowJob.id == job_id)
                .values(status=WorkflowStatus.PENDING, last_error=error[:500])
            )
            db.commit()
    except Exception as exc:
        logger.error("reset_job_to_pending_failed job_id=%s error=%s", job_id, exc)


@celery_app.task(name="app.workers.tasks.sweep_stale_jobs")
def sweep_stale_jobs() -> dict:
    """
    Safety net: finds PENDING workflow jobs that were never picked up
    (typically because Redis was briefly unavailable when end_meeting was called)
    and re-enqueues them.

    Runs every 2 minutes via Celery Beat (configured in celery_app.py).
    Worst-case workflow delay = STALE_JOB_THRESHOLD_MINUTES + 2 min sweeper cadence.
    """
    threshold = datetime.now(timezone.utc) - timedelta(minutes=settings.stale_job_threshold_minutes)

    with get_sync_db() as db:
        stale = db.execute(
            select(WorkflowJob)
            .where(WorkflowJob.status == WorkflowStatus.PENDING)
            .where(WorkflowJob.created_at < threshold)
        ).scalars().all()

    if not stale:
        return {"swept": 0}

    for job in stale:
        process_meeting_workflow.delay(str(job.meeting_id))
        logger.info("sweep_reenqueued meeting_id=%s job_age_minutes=%.1f", job.meeting_id,
                    (datetime.now(timezone.utc) - job.created_at.replace(tzinfo=timezone.utc)).total_seconds() / 60)

    logger.info("sweep_complete count=%d", len(stale))
    return {"swept": len(stale)}
