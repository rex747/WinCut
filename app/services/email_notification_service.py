import os, smtplib
from email.message import EmailMessage

def send_report(subject: str, body: str):
    recipients = [x.strip() for x in os.getenv("MARKETING_REPORT_EMAILS", "").split(",") if x.strip()]
    if not recipients:
        return
    host = os.getenv("SMTP_HOST", "")
    if not host:
        raise RuntimeError("SMTP_HOST is not configured")
    msg = EmailMessage()
    msg["Subject"] = subject
    msg["From"] = os.getenv("SMTP_FROM") or os.getenv("SMTP_USER", "")
    msg["To"] = ", ".join(recipients)
    msg.set_content(body)
    with smtplib.SMTP(host, int(os.getenv("SMTP_PORT", "587")), timeout=30) as smtp:
        if os.getenv("SMTP_STARTTLS", "true").lower() == "true":
            smtp.starttls()
        user, password = os.getenv("SMTP_USER", ""), os.getenv("SMTP_PASSWORD", "")
        if user:
            smtp.login(user, password)
        smtp.send_message(msg)
