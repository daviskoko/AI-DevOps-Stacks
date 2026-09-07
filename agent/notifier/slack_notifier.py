import os, requests

SLACK_WEBHOOK_URL = os.getenv("SLACK_WEBHOOK_URL")
SLACK_TIMEOUT = int(os.getenv("SLACK_TIMEOUT", "10"))


def send_slack_message(text: str):
    """Post to the Slack incoming webhook.

    No-op (not an error) when the webhook is unconfigured; raises on a real
    delivery failure so callers can fall back to another channel.
    """
    if not SLACK_WEBHOOK_URL:
        print("Slack webhook not configured.")
        return
    resp = requests.post(SLACK_WEBHOOK_URL, json={"text": text}, timeout=SLACK_TIMEOUT)
    resp.raise_for_status()
