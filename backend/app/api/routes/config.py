from fastapi import APIRouter

from app.config import settings
from app.schemas.meetings import DesktopConfigResponse

router = APIRouter(prefix="/config", tags=["config"])


@router.get("/desktop", response_model=DesktopConfigResponse)
async def get_desktop_config():
    """
    Desktop app calls this on startup and every 5 minutes.
    Changing CHUNK_INTERVAL_SECONDS in the env and restarting the API
    propagates the new value to all desktop clients — no code deploy needed.
    """
    return DesktopConfigResponse(
        chunk_interval_seconds=settings.chunk_interval_seconds,
        chunk_max_batch_size=settings.chunk_max_batch_size,
    )
