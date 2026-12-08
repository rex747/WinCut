import os, re, uuid
from pathlib import Path
from fastapi import (APIRouter, BackgroundTasks, Depends, File, Form,
                     HTTPException, Request, UploadFile)
from fastapi.responses import FileResponse, RedirectResponse
from fastapi.templating import Jinja2Templates
from sqlalchemy import select
from sqlalchemy.orm import Session
from .. import mailer
from ..database import TEMPLATES_DIR, SessionLocal, get_db
from ..deps import require_admin
from ..models import MarketingCampaign, MarketingMedia, MarketingPost, utcnow
from ..security import csrf_token, verify_csrf
from . import agent, publishers

router = APIRouter()
templates = Jinja2Templates(directory=str(TEMPLATES_DIR))
APP_BASE_URL = os.getenv("APP_BASE_URL", "http://127.0.0.1:8080")
PUBLIC_MEDIA_DIR = Path(os.getenv("PUBLIC_MEDIA_DIR", "/opt/wincut-portal/public_media")).resolve()
MEDIA_MAX = 512 * 1024 ** 2
MEDIA_EXT = {".mp4", ".mov", ".jpg", ".jpeg", ".png", ".webm"}
# facebook/instagram выключены по умолчанию — см. юридический раздел
ALLOWED_NETWORKS = [n.strip() for n in
                    os.getenv("MARKETING_NETWORKS", "vk,ok,reddit,x,tiktok").split(",") if n.strip()]

@router.get("/staff/marketing")
def marketing_page(request: Request, db: Session = Depends(get_db)):
    user = require_admin(request, db)
    campaigns = db.scalars(select(MarketingCampaign).order_by(MarketingCampaign.created_at.desc())).all()
    media = db.scalars(select(MarketingMedia).order_by(MarketingMedia.created_at.desc())).all()
    return templates.TemplateResponse(request=request, name="staff_marketing.html", context={
        "request": request, "user": user, "csrf": csrf_token(request),
        "campaigns": campaigns, "media": media, "networks": ALLOWED_NETWORKS,
        "mistral_ready": bool(os.getenv("MISTRAL_API_KEY"))})

@router.post("/staff/marketing/generate")
def generate(request: Request, db: Session = Depends(get_db),
             topic: str = Form(...), brief: str = Form(""),
             networks: list[str] = Form(...), lang: str = Form("ru"), csrf: str = Form(...)):
    user = require_admin(request, db)
    verify_csrf(request, csrf)
    nets = [n for n in networks if n in ALLOWED_NETWORKS]
    if not nets or len(topic.strip()) < 4:
        raise HTTPException(400, "Укажите тему и хотя бы одну разрешённую сеть")
    try:
        drafts = agent.generate_posts(topic.strip(), brief.strip(), nets, lang)
    except Exception as exc:
        raise HTTPException(502, f"Mistral: {exc}")
    camp = MarketingCampaign(topic=topic.strip()[:255], brief=brief.strip(), lang=lang, created_by=user.id)
    db.add(camp); db.commit(); db.refresh(camp)
    for d in drafts:
        db.add(MarketingPost(campaign_id=camp.id, network=d["network"], title=d["title"],
                             text=d["text"], hashtags=d["hashtags"], status="draft"))
    db.commit()
    mailer.notify("Mistral: черновики постов готовы",
                  f"Кампания #{camp.id}: {camp.topic}\nПостов: {len(drafts)}\n"
                  "Требуется проверка и подтверждение администратором.")
    return RedirectResponse("/staff/marketing", status_code=303)

@router.post("/staff/marketing/post/{pid}/save")
def save_post(pid: int, request: Request, db: Session = Depends(get_db),
              title: str = Form(""), text: str = Form(...),
              hashtags: str = Form(""), media_id: str = Form(""), csrf: str = Form(...)):
    require_admin(request, db)
    verify_csrf(request, csrf)
    post = db.get(MarketingPost, pid)
    if not post or post.status not in ("draft", "failed"):
        raise HTTPException(400)
    post.title, post.text = title.strip()[:300], text.strip()
    post.hashtags = hashtags.strip()[:400]
    post.media_id = int(media_id) if media_id.isdigit() else None
    db.commit()
    return RedirectResponse("/staff/marketing", status_code=303)

def _publish_job(pid: int) -> None:
    with SessionLocal() as db:
        post = db.get(MarketingPost, pid)
        if not post or post.status != "publishing":
            return
        text = post.text
        if post.hashtags:
            text += "\n\n" + " ".join("#" + h for h in post.hashtags.split())
        erid = os.getenv("AD_ERID", "").strip()
        if erid and post.network in ("vk", "ok"):
            text += f"\n\nРеклама. erid: {erid}"
        media_url = media_path = None
        if post.media_id:
            media = db.get(MarketingMedia, post.media_id)
            if media:
                media_url = f"{APP_BASE_URL}/public/media/{media.stored_name}"
                media_path = str(PUBLIC_MEDIA_DIR / media.stored_name)
        try:
            res = publishers.publish(post.network, post.title, text, media_url, media_path)
            post.status = "published"
            post.external_id, post.url, post.error = res.get("external_id", ""), res.get("url", ""), ""
        except Exception as exc:
            post.status, post.error = "failed", str(exc)[:2000]
        post.published_at = utcnow()
        db.commit()
        mailer.notify(f"Публикация {post.network}: {post.status}",
                      f"Кампания #{post.campaign_id} / пост #{post.id}\nСтатус: {post.status}\n"
                      f"ID: {post.external_id}\nURL: {post.url}\nОшибка: {post.error}\n\nТекст:\n{post.text}")

@router.post("/staff/marketing/post/{pid}/publish")
def publish_post(pid: int, request: Request, background: BackgroundTasks,
                 db: Session = Depends(get_db), csrf: str = Form(...)):
    require_admin(request, db)
    verify_csrf(request, csrf)
    post = db.get(MarketingPost, pid)
    if not post or post.status not in ("draft", "failed"):
        raise HTTPException(400, "Пост уже опубликован или в процессе")
    if post.network not in ALLOWED_NETWORKS:
        raise HTTPException(403, "Сеть отключена в MARKETING_NETWORKS")
    post.status = "publishing"
    db.commit()
    background.add_task(_publish_job, pid)
    return RedirectResponse("/staff/marketing", status_code=303)

@router.post("/staff/marketing/post/{pid}/reject")
def reject_post(pid: int, request: Request, db: Session = Depends(get_db), csrf: str = Form(...)):
    require_admin(request, db)
    verify_csrf(request, csrf)
    post = db.get(MarketingPost, pid)
    if post and post.status in ("draft", "failed"):
        post.status = "rejected"; db.commit()
    return RedirectResponse("/staff/marketing", status_code=303)

@router.post("/staff/marketing/media")
async def upload_media(request: Request, db: Session = Depends(get_db),
                       file: UploadFile = File(...), csrf: str = Form(...)):
    require_admin(request, db)
    verify_csrf(request, csrf)
    ext = Path(file.filename or "").suffix.lower()
    if ext not in MEDIA_EXT:
        raise HTTPException(400, "Допустимы mp4/mov/jpg/png/webm")
    PUBLIC_MEDIA_DIR.mkdir(parents=True, exist_ok=True)
    stored = uuid.uuid4().hex + ext
    size = 0
    with open(PUBLIC_MEDIA_DIR / stored, "wb") as f:
        while block := await file.read(1024 * 1024):
            size += len(block)
            if size > MEDIA_MAX:
                f.close(); (PUBLIC_MEDIA_DIR / stored).unlink(missing_ok=True)
                raise HTTPException(413, "Медиафайл больше 512 МБ")
            f.write(block)
    db.add(MarketingMedia(original_name=(file.filename or "")[:255], stored_name=stored, size_bytes=size))
    db.commit()
    return RedirectResponse("/staff/marketing", status_code=303)

@router.get("/public/media/{name}")
def public_media(name: str):
    if not re.fullmatch(r"[0-9a-f]{32}\.(mp4|mov|jpg|jpeg|png|webm)", name):
        raise HTTPException(404)
    path = PUBLIC_MEDIA_DIR / name
    if not path.exists():
        raise HTTPException(404)
    return FileResponse(path, headers={"Cache-Control": "public, max-age=86400"})
