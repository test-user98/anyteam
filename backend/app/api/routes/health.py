from fastapi import APIRouter
from sqlalchemy import text

from app.api.deps import DB

router = APIRouter(tags=["health"])


@router.get("/healthz")
async def health():
    return {"status": "ok"}


@router.get("/readyz")
async def readiness(db: DB):
    await db.execute(text("SELECT 1"))
    return {"status": "ok", "db": "reachable"}
