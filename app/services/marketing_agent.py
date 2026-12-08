import os
from sqlalchemy import select
from ..database import SessionLocal
from ..models import MarketingPublication
from ..social.base import SocialNotConfigured
from ..services.email_notification_service import send_report

PLATFORMS = ("vk", "ok", "facebook", "instagram", "reddit", "x", "tiktok")

def process_cycle():
    if os.getenv("MARKETING_ENABLED", "false").lower() != "true":
        return {"status": "disabled", "processed": 0}
    # Safe-by-default: no platform is published to until a real, reviewed
    # adapter and its platform-specific OAuth scopes are configured.
    report = ["Цикл WinCut marketing завершён.", "Автопубликация отключена для неподключённых API."]
    with SessionLocal() as db:
        pending = db.scalars(select(MarketingPublication).where(
            MarketingPublication.status == "queued")).all()
        for item in pending:
            item.status = "blocked_not_configured"
            item.error = "Нет активного проверенного API-адаптера."
            report.append(f"#{item.id} {item.platform}: публикация не выполнялась.")
        db.commit()
    try:
        send_report("WinCut marketing: отчёт цикла", "\\n".join(report))
    except Exception:
        pass
    return {"status": "completed_with_unconfigured_adapters", "processed": len(pending)}
