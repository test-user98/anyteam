"""
Notification service — treated as a blackbox.

Replace the log statements with your real notification backend
(email, Slack, push, webhooks). The method signatures are the stable contract.
"""
import logging

logger = logging.getLogger(__name__)


class NotificationService:
    def send_meeting_complete(self, meeting_id: str, result: dict) -> None:
        action_count = len(result.get("action_items", []))
        logger.info(
            "notification_sent event=meeting_complete meeting_id=%s action_items=%d",
            meeting_id,
            action_count,
        )

    def send_meeting_failed(self, meeting_id: str, error: str, attempts: int) -> None:
        """
        Called when the post-meeting workflow fails after all retries.
        Signals ops/user that manual review or re-trigger may be needed.
        """
        logger.error(
            "notification_sent event=meeting_workflow_failed meeting_id=%s attempts=%d error=%s",
            meeting_id,
            attempts,
            error,
        )
