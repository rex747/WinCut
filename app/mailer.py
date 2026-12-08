import logging, os, queue, smtplib, ssl, threading, time
from datetime import datetime, timedelta, timezone
from email.message import EmailMessage
from email.utils import formatdate
from zoneinfo import ZoneInfo

log = logging.getLogger("wincut.mailer")
SMTP_HOST = os.getenv("SMTP_HOST", "smtp.yandex.ru")
SMTP_PORT = int(os.getenv("SMTP_PORT", "465"))
SMTP_USER = os.getenv("SMTP_USER", "rex747@yandex.ru")
SMTP_PASSWORD = os.getenv("SMTP_APP_PASSWORD", "")   # пароль приложения Яндекс
REPORT_TO = os.getenv("REPORT_EMAIL", "rex747@yandex.ru")
MAIL_ENABLED = os.getenv("MAIL_ENABLED", "true").lower() == "true"
DIGEST_HOUR = int(os.getenv("DIGEST_HOUR_MSK", "20"))
_q: queue.Queue = queue.Queue(maxsize=2000)
_started = False

def notify(subject: str, body: str) -> None:
    if not MAIL_ENABLED or not SMTP_PASSWORD:
        log.info("MAIL(skip) %s", subject); return
    try:
        _q.put_nowait((f"[WinCut Portal] {subject}", body))
    except queue.Full:
        log.warning("Mail queue full: %s", subject)

def _send(subject: str, body: str) -> None:
    msg = EmailMessage()
    msg["From"], msg["To"], msg["Subject"] = SMTP_USER, REPORT_TO, subject
    msg["Date"] = formatdate(localtime=True)
    msg.set_content(body)
    with smtplib.SMTP_SSL(SMTP_HOST, SMTP_PORT, context=ssl.create_default_context(), timeout=30) as s:
        s.login(SMTP_USER, SMTP_PASSWORD)
        s.send_message(msg)

def _worker() -> None:
    while True:
        subject, body = _q.get()
        for attempt, delay in enumerate((0, 10, 30, 90)):
            if delay: time.sleep(delay)
            try:
                _send(subject, body); break
            except Exception as exc:
                log.warning("SMTP attempt %s failed: %s", attempt + 1, exc)
        _q.task_done()

def _daily_digest() -> None:
    from sqlalchemy import select, func
    from .database import SessionLocal
    from .models import Order, User, DownloadLog, Distribution, MarketingPost
    tz = ZoneInfo("Europe/Moscow")
    while True:
        now = datetime.now(tz)
        nxt = now.replace(hour=DIGEST_HOUR, minute=0, second=0, microsecond=0)
        if nxt <= now: nxt += timedelta(days=1)
        time.sleep(max(30, (nxt - now).total_seconds()))
        try:
            since = datetime.now(timezone.utc) - timedelta(days=1)
            with SessionLocal() as db:
                new_users = db.scalar(select(func.count(User.id)).where(User.created_at >= since))
                orders = db.execute(select(Order.status, func.count(Order.id))
                                    .where(Order.created_at >= since).group_by(Order.status)).all()
                revenue = db.scalar(select(func.coalesce(func.sum(Order.amount), 0))
                                    .where(Order.created_at >= since,
                                           Order.status.in_(["paid", "fulfilled"])))
                downloads = db.scalar(select(func.count(DownloadLog.id)).where(DownloadLog.created_at >= since))
                uploads = db.scalar(select(func.count(Distribution.id)).where(Distribution.created_at >= since))
                posts = db.execute(select(MarketingPost.status, func.count(MarketingPost.id))
                                   .where(MarketingPost.created_at >= since)
                                   .group_by(MarketingPost.status)).all()
            notify("Ежедневная сводка", "\n".join([
                "Сводка за 24 часа:",
                f"Новые пользователи: {new_users}",
                "Заказы: " + (", ".join(f"{s}={n}" for s, n in orders) or "нет"),
                f"Выручка (paid/fulfilled): {revenue} EUR",
                f"Скачиваний дистрибутивов: {downloads}",
                f"Загружено дистрибутивов: {uploads}",
                "Публикации: " + (", ".join(f"{s}={n}" for s, n in posts) or "нет"),
            ]))
        except Exception as exc:
            log.warning("digest failed: %s", exc)

def start() -> None:
    global _started
    if _started: return
    _started = True
    threading.Thread(target=_worker, name="mail-worker", daemon=True).start()
    threading.Thread(target=_daily_digest, name="mail-digest", daemon=True).start()
