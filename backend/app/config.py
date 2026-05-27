from pydantic_settings import BaseSettings


class Settings(BaseSettings):
    database_url: str = "postgresql+asyncpg://anyteam:anyteam@localhost:5432/anyteam"
    sync_database_url: str = "postgresql+psycopg2://anyteam:anyteam@localhost:5432/anyteam"
    redis_url: str = "redis://localhost:6379/0"

    # ── GenAI ────────────────────────────────────────────────────────────────
    genai_mock: bool = True
    # Retry settings for LLM API calls. All configurable without code deploy.
    genai_max_retries: int = 3
    genai_retry_base_delay_seconds: int = 5   # doubles each attempt: 5s, 10s, 20s

    # Prompt templates. Change in .env + restart API = no code deploy.
    summary_prompt: str = (
        "You are an expert sales analyst. Summarize this sales meeting transcript in 3-5 sentences, "
        "focusing on key topics discussed, customer sentiment, and outcome. Transcript:\n\n{transcript}"
    )
    action_items_prompt: str = (
        "Extract all action items from this sales meeting transcript. "
        "For each action item provide: description, owner (Sales Rep/Manager/SE/Customer), "
        "and due date if mentioned. Return as a JSON list. Transcript:\n\n{transcript}"
    )
    crm_prompt: str = (
        "Based on this sales meeting transcript, suggest CRM field updates. "
        "For each suggestion provide: field name, suggested value, and reason. "
        "Return as a JSON list. Transcript:\n\n{transcript}"
    )

    # ── Workflow ─────────────────────────────────────────────────────────────
    workflow_max_retries: int = 3
    # Grace period before the workflow starts after meeting ends.
    # Gives the desktop time to flush any remaining Whisper chunks.
    workflow_grace_period_seconds: int = 30
    # Sweeper re-enqueues PENDING jobs older than this threshold.
    # Worst-case delay = stale_job_threshold_minutes + sweeper cadence (2 min).
    stale_job_threshold_minutes: int = 5

    # ── Desktop sync ─────────────────────────────────────────────────────────
    # Desktop reads these from GET /v1/config/desktop.
    # Change env var + restart API = no code deploy required.
    chunk_interval_seconds: int = 30
    chunk_max_batch_size: int = 500

    model_config = {"env_file": ".env", "extra": "ignore"}


settings = Settings()
