import logging
from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from app.api.routes import config, health, meetings
from app.db.models import Base
from app.db.session import get_engine

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s %(message)s",
)
logger = logging.getLogger(__name__)


@asynccontextmanager
async def lifespan(application: FastAPI):
    # Startup
    async with get_engine().begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    logger.info("startup_complete tables_ready")
    yield
    # Shutdown
    await get_engine().dispose()
    logger.info("shutdown_complete")


app = FastAPI(
    title="AnyTeam Meeting Intelligence API",
    version="1.0.0",
    description=(
        "Receives sales meeting transcripts from the desktop app and triggers "
        "a post-meeting GenAI workflow (summary, action items, CRM suggestions).\n\n"
        "**Key endpoints**\n"
        "- `POST /v1/meetings` — start a meeting session\n"
        "- `POST /v1/meetings/{id}/chunks` — upload transcript batches (idempotent)\n"
        "- `POST /v1/meetings/{id}/end` — end meeting + trigger post-meeting workflow\n"
        "- `GET  /v1/meetings/{id}/result` — poll for GenAI output\n"
        "- `GET  /v1/config/desktop` — desktop app reads sync interval from here\n\n"
        "**Swagger UI**: `/docs` | **ReDoc**: `/redoc` | **OpenAPI JSON**: `/openapi.json`"
    ),
    docs_url="/docs",
    redoc_url="/redoc",
    openapi_url="/openapi.json",
    lifespan=lifespan,
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],  # Tighten to specific origins in production
    allow_methods=["*"],
    allow_headers=["*"],
)

app.include_router(health.router)
app.include_router(config.router, prefix="/v1")
app.include_router(meetings.router, prefix="/v1")
