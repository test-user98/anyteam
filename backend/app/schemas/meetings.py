from datetime import datetime
from uuid import UUID

from pydantic import BaseModel, Field


# ── Request schemas ──────────────────────────────────────────────────────────

class CreateMeetingRequest(BaseModel):
    user_id: UUID
    title: str | None = Field(None, max_length=500)


class TranscriptChunkIn(BaseModel):
    sequence_no: int = Field(..., ge=0, description="Zero-based, monotonically increasing")
    text: str = Field(..., min_length=1)
    speaker_label: str | None = Field(None, max_length=100)
    recorded_at: datetime


class UploadChunksRequest(BaseModel):
    chunks: list[TranscriptChunkIn] = Field(..., min_length=1, max_length=500)


class EndMeetingRequest(BaseModel):
    ended_at: datetime | None = Field(None, description="Client-reported end time; defaults to server time if omitted")
    # Desktop uploads its last buffered chunks atomically with the end signal.
    # This prevents the race where the final 30s batch is lost if the app crashes.
    final_chunks: list[TranscriptChunkIn] = Field(default_factory=list, max_length=500)


# ── Response schemas ─────────────────────────────────────────────────────────

class MeetingResponse(BaseModel):
    meeting_id: UUID
    user_id: UUID
    title: str | None
    status: str
    started_at: datetime
    ended_at: datetime | None


class UploadChunksResponse(BaseModel):
    meeting_id: UUID
    accepted: int
    skipped_duplicates: int


class EndMeetingResponse(BaseModel):
    meeting_id: UUID
    status: str
    workflow_triggered: bool
    already_ended: bool = False


class ActionItem(BaseModel):
    description: str
    owner: str | None = None
    due_date: str | None = None


class CRMSuggestion(BaseModel):
    field: str
    suggested_value: str
    reason: str


class MeetingResultResponse(BaseModel):
    meeting_id: UUID
    summary: str
    action_items: list[ActionItem]
    crm_suggestions: list[CRMSuggestion]
    generated_at: datetime


class DesktopConfigResponse(BaseModel):
    chunk_interval_seconds: int
    chunk_max_batch_size: int
    api_version: str = "1.0"


class MeetingStatusResponse(BaseModel):
    meeting_id: UUID
    status: str
    chunk_count: int
    started_at: datetime
    ended_at: datetime | None
    result_ready: bool
