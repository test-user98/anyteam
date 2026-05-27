# AnyTeam Meeting Intelligence — Backend

Receives sales meeting transcripts from the desktop app and runs a post-meeting GenAI workflow to produce a summary, action items, and CRM suggestions.

---

## Architecture

```
┌─────────────────────────────────────────────────────────────────────────────┐
│  Desktop App  (Whisper — blackbox)                                          │
│                                                                             │
│  ┌──────────────────────────────────────────────────────────────────────┐   │
│  │ Every CHUNK_INTERVAL_SECONDS (default 30s, runtime-configurable)     │   │
│  │   POST /v1/meetings/{id}/chunks   ← batch of transcript chunks       │   │
│  │                                                                      │   │
│  │ On meeting close:                                                    │   │
│  │   POST /v1/meetings/{id}/end  { final_chunks: [...] }               │   │
│  │         ↑ uploads last buffered chunks atomically with end signal    │   │
│  └──────────────────────────────────────────────────────────────────────┘   │
└───────────────────────────────┬─────────────────────────────────────────────┘
                                │ HTTPS
                                ▼
┌─────────────────────────────────────────────────────────────────────────────┐
│  FastAPI Backend                                                            │
│                                                                             │
│  POST /v1/meetings/{id}/chunks                                              │
│    • Stores chunks in PostgreSQL                                            │
│    • Idempotent: duplicate (meeting_id, seq_no) silently skipped            │
│                                                                             │
│  POST /v1/meetings/{id}/end                                                 │
│    • Atomic UPDATE: ACTIVE → ENDING (WHERE status='active')                 │
│    • INSERT workflow_job ON CONFLICT(meeting_id) DO NOTHING  ←── exactly-once│
│    • Enqueues Celery task with countdown=WORKFLOW_GRACE_PERIOD_SECONDS      │
│    • If enqueue fails → job stays PENDING → sweeper picks it up             │
└───────────────┬─────────────────────────────────────────────────────────────┘
                │
        ┌───────┴────────┐
        │                │
        ▼                ▼
┌──────────────┐  ┌─────────────────────────────────────────────────────────┐
│  PostgreSQL  │  │  Redis Queue                                            │
│              │  └───────────────────────┬─────────────────────────────────┘
│  meetings    │                          │
│  chunks      │                          ▼
│  workflow_   │  ┌─────────────────────────────────────────────────────────┐
│    jobs      │  │  Celery Worker                                          │
│  results     │  │                                                         │
└──────────────┘  │  1. Claim PENDING job (FOR UPDATE SKIP LOCKED)          │
        ▲         │  2. Wait grace period (already elapsed via countdown)    │
        │         │  3. Fetch full transcript                                │
        └─────────│  4. GenAI: summary + action items + CRM suggestions      │
                  │     └─ 3 retries, exponential backoff (5s, 10s, 20s)     │
                  │  5. Save MeetingResult                                   │
                  │  6. Mark COMPLETED, notify user                          │
                  │  7. On permanent failure → notify + mark FAILED          │
                  └─────────────────────────────────────────────────────────┘

┌─────────────────────────────────────────────────────────────────────────────┐
│  Celery Beat (every 2 min)                                                  │
│  sweep_stale_jobs: finds PENDING jobs older than STALE_JOB_THRESHOLD_MINUTES│
│  and re-enqueues them. Safety net for Redis blips at end_meeting time.      │
└─────────────────────────────────────────────────────────────────────────────┘
```

---

## Data Flow

```
Desktop calls POST /v1/meetings → gets meeting_id

Every 30s:
  Desktop calls POST /v1/meetings/{id}/chunks  { chunks: [{seq_no, text, recorded_at}] }
  Backend: upsert chunks, skip duplicates silently

Meeting ends:
  Desktop calls POST /v1/meetings/{id}/end  { final_chunks: [...] }
  Backend:
    1. UPDATE meetings SET status='ending' WHERE status='active'   ← atomic
    2. INSERT workflow_jobs(meeting_id) ON CONFLICT DO NOTHING      ← exactly once
    3. apply_async(process_meeting_workflow, countdown=30s)         ← grace period

30 seconds later, Celery worker starts:
    1. SELECT ... FOR UPDATE SKIP LOCKED WHERE status='pending'     ← claim job
    2. Fetch all chunks ordered by seq_no, log any gaps
    3. GenAIService.generate(transcript)  — retries up to 3x with backoff
    4. Save summary + action_items + crm_suggestions
    5. Mark meeting COMPLETED, notify user

Desktop polls:
  GET /v1/meetings/{id}         → check status
  GET /v1/meetings/{id}/result  → get output once ready
```

---

## Exactly-Once Guarantee

The `workflow_jobs` table has `UNIQUE(meeting_id)`. No matter how many times `end_meeting` is called (network retries, desktop bugs, concurrent requests), exactly one row is ever inserted. The DB constraint is the guarantee — not application-level locking.

```sql
INSERT INTO workflow_jobs (id, meeting_id, status)
VALUES (?, ?, 'pending')
ON CONFLICT (meeting_id) DO NOTHING
```

---

## Edge Cases Handled

| Scenario | How it's handled |
|---|---|
| Desktop retries chunk upload | `UNIQUE(meeting_id, seq_no)` — duplicates silently skipped, returns `skipped_duplicates` count |
| Desktop crashes before sending last chunks | `final_chunks` field in `end_meeting` request — last buffer uploaded atomically with end signal |
| `end_meeting` called multiple times | Atomic `UPDATE WHERE status='active'` + `ON CONFLICT DO NOTHING` on job insert |
| Redis unavailable at `end_meeting` time | Job is committed to DB as PENDING; sweeper re-enqueues every 2 min |
| Two workers racing on the same job | `FOR UPDATE SKIP LOCKED` — only one worker claims the job |
| GenAI API call fails | 3 internal retries with exponential backoff (configurable). If all fail → Celery outer retry |
| All retries exhausted | `on_failure` marks job FAILED, updates meeting status, fires failure notification |
| Meeting ends with no chunks | Worker logs warning, GenAI called with empty string, workflow completes |
| Sequence number gaps (dropped chunks) | Worker logs gaps before processing — ops can see which seq numbers are missing |
| Worker crashes mid-execution | Job is reset to PENDING by `_reset_job_to_pending`; sweeper or Celery retry picks it up |
| Desktop slow to flush Whisper output | `WORKFLOW_GRACE_PERIOD_SECONDS` (default 30s) — worker delayed, desktop has time to upload |

---

## API Reference

**Swagger UI**: `http://localhost:8000/docs`
**ReDoc**: `http://localhost:8000/redoc`
**OpenAPI JSON**: `http://localhost:8000/openapi.json`

| Method | Path | Description |
|---|---|---|
| `POST` | `/v1/meetings` | Create a meeting session |
| `POST` | `/v1/meetings/{id}/chunks` | Upload transcript batch (idempotent) |
| `POST` | `/v1/meetings/{id}/end` | End meeting + trigger workflow |
| `GET` | `/v1/meetings/{id}` | Poll meeting status + chunk count |
| `GET` | `/v1/meetings/{id}/result` | Get GenAI output (404 until ready) |
| `GET` | `/v1/config/desktop` | Desktop reads sync interval |
| `GET` | `/healthz` | Liveness probe |
| `GET` | `/readyz` | Readiness probe (checks DB) |

---

## Runtime Configuration (no code deploy)

All values in `.env`. Restart API or worker to apply.

| Variable | Default | Description |
|---|---|---|
| `CHUNK_INTERVAL_SECONDS` | `30` | Desktop sync interval. Desktop reads from `/v1/config/desktop`. |
| `CHUNK_MAX_BATCH_SIZE` | `500` | Max chunks per upload request. |
| `WORKFLOW_GRACE_PERIOD_SECONDS` | `30` | Delay before workflow starts after meeting ends. |
| `STALE_JOB_THRESHOLD_MINUTES` | `5` | Jobs older than this are swept up and re-enqueued. |
| `GENAI_MAX_RETRIES` | `3` | LLM API retry count. |
| `GENAI_RETRY_BASE_DELAY_SECONDS` | `5` | Backoff base: 5s → 10s → 20s. |
| `GENAI_MOCK` | `true` | Use mock GenAI (no LLM API key needed in dev). |
| `SUMMARY_PROMPT` | *(see config.py)* | Prompt template for meeting summary. |
| `ACTION_ITEMS_PROMPT` | *(see config.py)* | Prompt template for action items. |
| `CRM_PROMPT` | *(see config.py)* | Prompt template for CRM suggestions. |

---

## Running Locally

### Prerequisites
- Docker Desktop
- OR: PostgreSQL + Redis running locally

### With Docker (recommended)

```bash
cd test1
docker-compose up --build
```

Services:
- API: `http://localhost:8000` | Swagger: `http://localhost:8000/docs`
- PostgreSQL: `localhost:5432`
- Redis: `localhost:6379`

### Without Docker (local dev)

```bash
cd test1/backend

# Copy env
cp .env.example .env

# Create venv (64-bit Python 3.13 required)
python -m venv .venv
.venv\Scripts\activate          # Windows
# source .venv/bin/activate     # Linux/macOS

pip install -r requirements.txt

# Start API
uvicorn app.main:app --reload --host 0.0.0.0 --port 8000

# Start worker (separate terminal)
celery -A app.workers.celery_app worker --loglevel=info --concurrency=4

# Start beat scheduler (separate terminal)
celery -A app.workers.celery_app beat --loglevel=info
```

---

## Running Tests

Tests use SQLite in-memory — no PostgreSQL or Redis needed.

```bash
cd test1/backend

# Install test deps (no PostgreSQL drivers required)
pip install -r requirements-test.txt

# Run all tests
python -m pytest tests/ -v

# Run specific suite
python -m pytest tests/test_idempotency.py -v
python -m pytest tests/test_worker.py -v
```

**35 tests covering:**
- Happy path (create meeting, upload chunks, end, poll result)
- Chunk deduplication (same seq_no, same batch retried)
- `end_meeting` idempotency (called 5x → exactly 1 job)
- Final chunks atomic upload
- Enqueue failure → job persisted in DB for sweeper
- Worker: skip if no pending job, process correctly, handle empty transcript
- Worker: retry on GenAI failure, permanent failure notification
- Sweeper: re-enqueues stale jobs
- Desktop config endpoint reflects settings

---

## Scale

| Metric | Value |
|---|---|
| Concurrent active meetings | ~600 (10/min × 60 min avg) |
| Chunk uploads | ~20 req/s |
| Post-meeting workflows | 10/min (1 every 6 seconds) |
| Worker concurrency needed | 1–2 workers handles peak load |

---

## Production Checklist

- [ ] Replace `GenAIService._real()` with your LLM integration
- [ ] Replace `NotificationService` methods with real email/Slack/push
- [ ] Set `GENAI_MOCK=false` and provide LLM API keys
- [ ] Tighten CORS `allow_origins` in `main.py`
- [ ] Add authentication middleware (API key or JWT)
- [ ] Run Alembic migrations instead of `create_all` on startup
- [ ] Set up PostgreSQL connection pooling (PgBouncer)
- [ ] Configure Celery worker autoscaling
- [ ] Add Prometheus metrics + Grafana dashboard
