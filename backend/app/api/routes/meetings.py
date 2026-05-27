import logging
import uuid
from uuid import UUID

from fastapi import APIRouter, HTTPException
from sqlalchemy import and_, func, select, update
from sqlalchemy.exc import IntegrityError

from app.api.deps import DB
from app.config import settings
from app.db.models import Meeting, MeetingResult, MeetingStatus, TranscriptChunk, WorkflowJob
from app.schemas.meetings import (
    ActionItem,
    CRMSuggestion,
    CreateMeetingRequest,
    EndMeetingRequest,
    EndMeetingResponse,
    MeetingResponse,
    MeetingResultResponse,
    MeetingStatusResponse,
    UploadChunksRequest,
    UploadChunksResponse,
)

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/meetings", tags=["meetings"])


@router.post("", response_model=MeetingResponse, status_code=201)
async def create_meeting(body: CreateMeetingRequest, db: DB):
    meeting = Meeting(user_id=body.user_id, title=body.title)
    db.add(meeting)
    await db.commit()
    await db.refresh(meeting)
    logger.info("meeting_created meeting_id=%s user_id=%s", meeting.id, meeting.user_id)
    return MeetingResponse(
        meeting_id=meeting.id,
        user_id=meeting.user_id,
        title=meeting.title,
        status=meeting.status,
        started_at=meeting.started_at,
        ended_at=meeting.ended_at,
    )


@router.post("/{meeting_id}/chunks", response_model=UploadChunksResponse)
async def upload_chunks(meeting_id: UUID, body: UploadChunksRequest, db: DB):
    """
    Idempotent chunk upload. Duplicate (meeting_id, sequence_no) pairs are silently
    skipped — the desktop app can safely retry failed batches without corrupting data.
    """
    meeting = await db.get(Meeting, meeting_id)
    if meeting is None:
        raise HTTPException(status_code=404, detail="Meeting not found")
    if meeting.status not in (MeetingStatus.ACTIVE, MeetingStatus.ENDING):
        raise HTTPException(
            status_code=409,
            detail=f"Cannot upload chunks to a meeting in '{meeting.status}' status",
        )

    accepted, skipped = await _persist_chunks(db, meeting_id, body.chunks)
    await db.commit()

    logger.info("chunks_uploaded meeting_id=%s accepted=%d skipped=%d", meeting_id, accepted, skipped)
    return UploadChunksResponse(meeting_id=meeting_id, accepted=accepted, skipped_duplicates=skipped)


@router.post("/{meeting_id}/end", response_model=EndMeetingResponse)
async def end_meeting(meeting_id: UUID, body: EndMeetingRequest, db: DB):
    """
    Ends a meeting and triggers the post-meeting workflow exactly once.

    Idempotency guarantees:
    - Atomic UPDATE WHERE status='active' prevents double transitions.
    - WorkflowJob UNIQUE(meeting_id) ensures exactly one job row regardless of retries.
    - If Celery enqueue fails, the Beat sweeper re-enqueues any PENDING jobs.

    Failure-safe final chunk upload:
    - body.final_chunks lets the desktop flush its local buffer atomically with the
      end signal, so no transcript is lost if the last 30s batch hadn't been sent yet.
    """
    ended_at = body.ended_at or func.now()

    # Atomic state machine: ACTIVE → ENDING only
    result = await db.execute(
        update(Meeting)
        .where(and_(Meeting.id == meeting_id, Meeting.status == MeetingStatus.ACTIVE))
        .values(status=MeetingStatus.ENDING, ended_at=ended_at)
        .returning(Meeting.id)
    )
    transitioned = result.fetchone() is not None

    if not transitioned:
        meeting = await db.get(Meeting, meeting_id)
        if meeting is None:
            raise HTTPException(status_code=404, detail="Meeting not found")
        logger.info("end_meeting_idempotent meeting_id=%s status=%s", meeting_id, meeting.status)
        return EndMeetingResponse(
            meeting_id=meeting_id,
            status=meeting.status,
            workflow_triggered=False,
            already_ended=True,
        )

    # Upload any final chunks the desktop buffered locally
    if body.final_chunks:
        accepted, skipped = await _persist_chunks(db, meeting_id, body.final_chunks)
        logger.info("final_chunks_uploaded meeting_id=%s accepted=%d skipped=%d", meeting_id, accepted, skipped)

    # Exactly-once job creation via UNIQUE(meeting_id) constraint
    job_created = False
    async with db.begin_nested() as sp:
        try:
            db.add(WorkflowJob(id=uuid.uuid4(), meeting_id=meeting_id))
            await db.flush()
            job_created = True
        except IntegrityError:
            await sp.rollback()

    await db.commit()

    if job_created:
        try:
            _enqueue_workflow(str(meeting_id))
        except Exception as exc:
            # Job is committed to DB — sweeper will re-enqueue. Never fail the request.
            logger.warning("enqueue_failed_in_handler meeting_id=%s error=%s", meeting_id, exc)

    logger.info("meeting_ended meeting_id=%s job_created=%s", meeting_id, job_created)
    return EndMeetingResponse(
        meeting_id=meeting_id,
        status=MeetingStatus.ENDING,
        workflow_triggered=job_created,
    )


@router.get("/{meeting_id}", response_model=MeetingStatusResponse)
async def get_meeting_status(meeting_id: UUID, db: DB):
    meeting = await db.get(Meeting, meeting_id)
    if meeting is None:
        raise HTTPException(status_code=404, detail="Meeting not found")

    chunk_count = (
        await db.execute(select(func.count()).where(TranscriptChunk.meeting_id == meeting_id))
    ).scalar_one()

    result_ready = (
        await db.execute(select(MeetingResult.id).where(MeetingResult.meeting_id == meeting_id))
    ).scalar_one_or_none() is not None

    return MeetingStatusResponse(
        meeting_id=meeting.id,
        status=meeting.status,
        chunk_count=chunk_count,
        started_at=meeting.started_at,
        ended_at=meeting.ended_at,
        result_ready=result_ready,
    )


@router.get("/{meeting_id}/result", response_model=MeetingResultResponse)
async def get_meeting_result(meeting_id: UUID, db: DB):
    row = await db.execute(select(MeetingResult).where(MeetingResult.meeting_id == meeting_id))
    result = row.scalar_one_or_none()
    if result is None:
        meeting = await db.get(Meeting, meeting_id)
        if meeting is None:
            raise HTTPException(status_code=404, detail="Meeting not found")
        raise HTTPException(
            status_code=404,
            detail=f"Result not ready yet. Meeting status: {meeting.status}",
        )

    return MeetingResultResponse(
        meeting_id=result.meeting_id,
        summary=result.summary,
        action_items=[ActionItem(**item) for item in result.action_items],
        crm_suggestions=[CRMSuggestion(**s) for s in result.crm_suggestions],
        generated_at=result.generated_at,
    )


# ── Helpers ──────────────────────────────────────────────────────────────────

async def _persist_chunks(db, meeting_id: UUID, chunks) -> tuple[int, int]:
    """Insert chunks, silently skipping duplicates. Returns (accepted, skipped)."""
    accepted = skipped = 0
    for chunk_in in chunks:
        async with db.begin_nested() as sp:
            try:
                db.add(TranscriptChunk(
                    id=uuid.uuid4(),
                    meeting_id=meeting_id,
                    sequence_no=chunk_in.sequence_no,
                    text=chunk_in.text,
                    speaker_label=chunk_in.speaker_label,
                    recorded_at=chunk_in.recorded_at,
                ))
                await db.flush()
                accepted += 1
            except IntegrityError:
                await sp.rollback()
                skipped += 1
    return accepted, skipped


def _enqueue_workflow(meeting_id: str) -> None:
    """
    Best-effort enqueue with grace period countdown.
    The task will not start until workflow_grace_period_seconds have elapsed,
    giving the desktop time to flush any remaining Whisper chunks.
    If this call fails (Redis blip), the sweeper beat will re-enqueue the job.
    """
    try:
        from app.workers.tasks import process_meeting_workflow
        process_meeting_workflow.apply_async(
            args=[meeting_id],
            countdown=settings.workflow_grace_period_seconds,
        )
        logger.info(
            "workflow_enqueued meeting_id=%s grace_period_seconds=%d",
            meeting_id,
            settings.workflow_grace_period_seconds,
        )
    except Exception as exc:
        logger.warning("enqueue_failed meeting_id=%s error=%s", meeting_id, exc)
