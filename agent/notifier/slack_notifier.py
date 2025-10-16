import os, requests

SLACK_WEBHOOK_URL = os.getenv("SLACK_WEBHOOK_URL")

def send_slack_message(text: str):
    if not SLACK_WEBHOOK_URL:
        print("Slack webhook not configured.")
        return
    payload = {"text": text}
    requests.post(SLACK_WEBHOOK_URL, json=payload)
