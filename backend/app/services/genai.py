"""
GenAI service — treated as a blackbox for the real LLM.

Key behaviors:
- Retries up to genai_max_retries times with exponential backoff.
- All retry attempts are logged with attempt count and error.
- If all retries fail, raises GenAIError — caller is responsible for
  notifying the notification service and updating status.
- Prompt templates are fully configurable via env vars (no code deploy needed).
"""
import logging
import time

from app.config import settings

logger = logging.getLogger(__name__)


class GenAIError(Exception):
    """Raised when GenAI fails after all retries."""


class GenAIService:
    def generate(self, transcript: str) -> dict:
        last_exc: Exception | None = None

        for attempt in range(1, settings.genai_max_retries + 1):
            try:
                result = self._call(transcript)
                if attempt > 1:
                    logger.info("genai_success_after_retry attempt=%d", attempt)
                return result

            except Exception as exc:
                last_exc = exc
                if attempt < settings.genai_max_retries:
                    delay = settings.genai_retry_base_delay_seconds * (2 ** (attempt - 1))
                    logger.warning(
                        "genai_retry attempt=%d/%d delay_seconds=%d error=%s",
                        attempt,
                        settings.genai_max_retries,
                        delay,
                        exc,
                    )
                    time.sleep(delay)
                else:
                    logger.error(
                        "genai_failed_all_retries attempts=%d error=%s",
                        settings.genai_max_retries,
                        exc,
                        exc_info=True,
                    )

        raise GenAIError(
            f"GenAI failed after {settings.genai_max_retries} attempts: {last_exc}"
        ) from last_exc

    def _call(self, transcript: str) -> dict:
        if settings.genai_mock:
            return self._mock(transcript)
        return self._real(transcript)  # pragma: no cover

    def _mock(self, transcript: str) -> dict:
        word_count = len(transcript.split()) if transcript.strip() else 0
        latency = max(0.05, word_count / 2000)
        time.sleep(latency)

        preview = (transcript[:100].replace("\n", " ") + "...") if transcript.strip() else "(empty transcript)"
        logger.info("genai_mock_generate word_count=%d latency=%.2fs", word_count, latency)

        return {
            "summary": (
                f"The sales meeting covered key topics including product demo, pricing, and next steps. "
                f"Preview: \"{preview}\""
            ),
            "action_items": [
                {"description": "Send follow-up proposal", "owner": "Sales Rep", "due_date": "2 business days"},
                {"description": "Schedule technical deep-dive", "owner": "Solutions Engineer", "due_date": "1 week"},
                {"description": "Update deal stage in CRM", "owner": "Sales Rep", "due_date": "today"},
            ],
            "crm_suggestions": [
                {"field": "deal_stage", "suggested_value": "Proposal Sent", "reason": "Prospect requested formal proposal"},
                {"field": "next_step", "suggested_value": "Technical review call", "reason": "Integration questions raised"},
                {"field": "deal_value", "suggested_value": "Enterprise tier", "reason": "Team size > 500 seats mentioned"},
            ],
        }

    def _real(self, transcript: str) -> dict:  # pragma: no cover  # noqa: ARG002
        raise NotImplementedError(
            "Replace with real LLM integration. "
            "Use settings.summary_prompt, settings.action_items_prompt, settings.crm_prompt "
            "as the prompt templates, formatted with transcript=<transcript>."
        )
