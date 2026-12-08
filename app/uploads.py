import hashlib, os, re, shutil, subprocess, uuid
from pathlib import Path
from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import JSONResponse, RedirectResponse
from fastapi.templating import Jinja2Templates
from sqlalchemy import select
from sqlalchemy.orm import Session
from . import mailer
from .database import TEMPLATES_DIR, get_db
from .deps import require_admin
from .models import Distribution, SoftwareVersion, UploadSession
from .security import csrf_token, verify_csrf

router = APIRouter()
templates = Jinja2Templates(directory=str(TEMPLATES_DIR))
MAX_SIZE = 2 * 1024 ** 3            # 2 ГиБ
CHUNK_SIZE = 16 * 1024 ** 2
CHUNK_MAX = 32 * 1024 ** 2
PRIVATE_DIR = Path(os.getenv("PRIVATE_STORAGE_DIR", "/opt/wincut-portal/private_files")).resolve()
PARTS_DIR = PRIVATE_DIR / ".parts"

def _dirs() -> None:
    PRIVATE_DIR.mkdir(parents=True, exist_ok=True)
    PARTS_DIR.mkdir(parents=True, exist_ok=True)

def _ext(name: str) -> str:
    m = re.search(r"(\.[A-Za-z0-9]{1,12})$", name or "")
    return m.group(1).lower() if m else ""

def _session(db: Session, sid: str) -> UploadSession:
    if not re.fullmatch(r"[0-9a-f]{32}", sid or ""):
        raise HTTPException(404)
    sess = db.get(UploadSession, sid)
    if not sess:
        raise HTTPException(404)
    return sess

@router.get("/staff/uploads")
def uploads_page(request: Request, db: Session = Depends(get_db)):
    user = require_admin(request, db)
    versions = db.scalars(select(SoftwareVersion).order_by(SoftwareVersion.sort_order)).all()
    dists = db.scalars(select(Distribution).order_by(Distribution.created_at.desc())).all()
    return templates.TemplateResponse(request=request, name="staff_uploads.html", context={
        "request": request, "user": user, "csrf": csrf_token(request),
        "versions": versions, "dists": dists,
        "max_gb": MAX_SIZE // 1024 ** 3, "chunk_mb": CHUNK_SIZE // 1024 ** 2})

@router.post("/staff/uploads/init")
def upload_init(request: Request, db: Session = Depends(get_db),
                filename: str = Form(...), size: int = Form(...),
                version_id: int = Form(...), csrf: str = Form(...)):
    user = require_admin(request, db)
    verify_csrf(request, csrf)
    _dirs()
    if not 0 < size <= MAX_SIZE:
        raise HTTPException(400, "Размер должен быть от 1 байта до 2 ГиБ")
    if not db.get(SoftwareVersion, version_id):
        raise HTTPException(404, "Версия не найдена")
    if shutil.disk_usage(PRIVATE_DIR).free < size + 1024 ** 3:
        raise HTTPException(507, "Недостаточно места на диске сервера")
    sess = UploadSession(id=uuid.uuid4().hex, filename=filename.strip()[:255],
                         total_size=size, received=0, version_id=version_id, created_by=user.id)
    db.add(sess); db.commit()
    (PARTS_DIR / sess.id).touch()
    return JSONResponse({"upload_id": sess.id, "chunk_size": CHUNK_SIZE})

@router.get("/staff/uploads/{sid}/status")
def upload_status(sid: str, request: Request, db: Session = Depends(get_db)):
    require_admin(request, db)
    sess = _session(db, sid)
    return JSONResponse({"received": sess.received, "total": sess.total_size})

@router.put("/staff/uploads/{sid}/chunk")
async def upload_chunk(sid: str, request: Request, offset: int, db: Session = Depends(get_db)):
    require_admin(request, db)
    verify_csrf(request, request.headers.get("x-csrf-token", ""))
    sess = _session(db, sid)
    if offset != sess.received:
        raise HTTPException(409, f"Ожидается offset {sess.received}")
    written = 0
    with open(PARTS_DIR / sid, "r+b") as f:
        f.seek(offset)
        async for block in request.stream():
            written += len(block)
            if written > CHUNK_MAX or offset + written > sess.total_size:
                raise HTTPException(413, "Чанк слишком велик")
            f.write(block)
    sess.received = offset + written
    db.commit()
    return JSONResponse({"received": sess.received})

@router.post("/staff/uploads/{sid}/complete")
def upload_complete(sid: str, request: Request, db: Session = Depends(get_db),
                    csrf: str = Form(...), notes: str = Form("")):
    user = require_admin(request, db)
    verify_csrf(request, csrf)
    sess = _session(db, sid)
    part = PARTS_DIR / sid
    if sess.received != sess.total_size or not part.exists() or part.stat().st_size != sess.total_size:
        raise HTTPException(400, "Загрузка не завершена или размер не совпадает")
    if os.getenv("CLAMAV_SCAN", "false").lower() == "true" and shutil.which("clamdscan"):
        if subprocess.run(["clamdscan", "--no-summary", str(part)], capture_output=True).returncode != 0:
            part.unlink(missing_ok=True); db.delete(sess); db.commit()
            raise HTTPException(400, "Файл не прошёл антивирусную проверку")
    h = hashlib.sha256()
    with open(part, "rb") as f:
        for block in iter(lambda: f.read(1024 * 1024), b""):
            h.update(block)
    stored = f"{sid}{_ext(sess.filename)}"
    shutil.move(str(part), str(PRIVATE_DIR / stored))
    dist = Distribution(version_id=sess.version_id, filename=sess.filename, stored_name=stored,
                        size_bytes=sess.total_size, sha256=h.hexdigest(),
                        notes=notes.strip(), uploaded_by=user.id)
    db.add(dist); db.delete(sess); db.commit(); db.refresh(dist)
    mailer.notify("Загружен дистрибутив",
                  f"Версия: {dist.version.name}\nФайл: {dist.filename}\n"
                  f"Размер: {dist.size_bytes} байт\nSHA-256: {dist.sha256}\nЗагрузил: {user.email}")
    return JSONResponse({"ok": True, "distribution_id": dist.id, "sha256": dist.sha256})

@router.post("/staff/distributions/{did}/delete")
def distribution_delete(did: int, request: Request, db: Session = Depends(get_db), csrf: str = Form(...)):
    user = require_admin(request, db)
    verify_csrf(request, csrf)
    dist = db.get(Distribution, did)
    if not dist:
        raise HTTPException(404)
    (PRIVATE_DIR / dist.stored_name).unlink(missing_ok=True)
    name = dist.filename
    db.delete(dist); db.commit()
    mailer.notify("Удалён дистрибутив", f"{name} удалил {user.email}")
    return RedirectResponse("/staff/uploads", status_code=303)
