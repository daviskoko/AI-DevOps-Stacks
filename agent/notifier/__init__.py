"""Unified notification dispatch for the agent.

Channels are selected with the NOTIFY_CHANNELS env var (comma-separated, any
of: ``slack``, ``email``; default ``slack``). A channel whose own credentials
are not configured is silently skipped, so listing a channel is safe even
before it is wired up.

If ``slack`` is a selected channel and its delivery *fails* (not merely
unconfigured), a configured email address is used as a best-effort fallback
even when ``email`` was not listed.
"""

import logging
import os

from .slack_notifier import send_slack_message
from .email_notifier import send_email, email_configured

logger = logging.getLogger("agent.notifier")

DEFAULT_CHANNELS = "slack"


def _channels():
    raw = os.getenv("NOTIFY_CHANNELS", DEFAULT_CHANNELS)
    return [c.strip().lower() for c in raw.split(",") if c.strip()]


def notify(text, subject="AI DevOps Agent"):
    """Send ``text`` to every configured channel. Never raises.

    Returns the list of channels that accepted the message.
    """
    channels = _channels()
    delivered = []
    slack_failed = False

    for ch in channels:
        try:
            if ch == "slack":
                send_slack_message(text)
                delivered.append("slack")
            elif ch == "email":
                send_email(subject, text)
                delivered.append("email")
            else:
                logger.warning("ignoring unknown NOTIFY_CHANNELS entry: %r", ch)
        except Exception as exc:  # a broken channel must not kill the agent loop
            logger.warning("notification via %s failed: %s", ch, exc)
            if ch == "slack":
                slack_failed = True

    if slack_failed and "email" not in channels and email_configured():
        try:
            send_email(subject, text)
            delivered.append("email(fallback)")
            logger.info("delivered notification via email after Slack failure")
        except Exception as exc:
            logger.warning("email fallback also failed: %s", exc)

    if not delivered:
        logger.info("notification not delivered by any channel (selected=%s)", channels)
    return delivered


__all__ = ["notify", "send_slack_message", "send_email"]
