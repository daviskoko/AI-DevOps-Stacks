"""Email (SMTP-over-Gmail) notification channel.

EMAIL_PASSWORD is a Gmail *app password* read from the environment (plaintext
in .env). Use a dedicated low-privilege sending account and rotate the app
password regularly - see SECURITY.md.

Selected via NOTIFY_CHANNELS (see agent/notifier/__init__.py); not used unless
listed there or reached as the Slack fallback.
"""
import os
import smtplib
from email.mime.text import MIMEText

SMTP_HOST = os.getenv("EMAIL_SMTP_HOST", "smtp.gmail.com")
SMTP_PORT = int(os.getenv("EMAIL_SMTP_PORT", "465"))
SMTP_TIMEOUT = int(os.getenv("EMAIL_SMTP_TIMEOUT", "15"))


def email_configured() -> bool:
    return all(os.getenv(k) for k in ("EMAIL_SENDER", "EMAIL_RECIPIENT", "EMAIL_PASSWORD"))


def send_email(subject, body):
    sender = os.getenv("EMAIL_SENDER")
    recipient = os.getenv("EMAIL_RECIPIENT")
    password = os.getenv("EMAIL_PASSWORD")
    if not all([sender, recipient, password]):
        print("Email environment variables not set.")
        return

    msg = MIMEText(body)
    msg["Subject"] = subject
    msg["From"] = sender
    msg["To"] = recipient

    with smtplib.SMTP_SSL(SMTP_HOST, SMTP_PORT, timeout=SMTP_TIMEOUT) as server:
        server.login(sender, password)
        server.send_message(msg)
