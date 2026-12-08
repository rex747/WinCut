import re
from pathlib import Path
from urllib.parse import quote
from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import FileResponse, StreamingResponse
from fastapi.templating import Jinja2Templates
from sqlalchemy import select
from sqlalchemy.orm import Session
from .database import TEMPLATES_DIR, get_db
from .deps import require_user
from .models import Distribution, DownloadLog, License
from .security import csrf_token
from .uploads import PRIVATE_DIR

router = APIRouter()
templates = Jinja2Templates(directory=str(TEMPLATES_DIR))

def _allowed(db: Session, user, dist: Distribution) -> bool:
    if user.role == "admin":
        return True
    return db.scalar(select(License).where(License.user_id == user.id,
                                           License.version_id == dist.version_id,
                                           License.status == "active")) is not None

@router.get("/downloads")
def downloads_page(request: Request, db: Session = Depends(get_db)):
    user = require_user(request, db)
    if user.role == "admin":
        dists = db.scalars(select(Distribution).order_by(Distribution.created_at.desc())).all()
    else:
        vids = db.scalars(select(License.version_id).where(License.user_id == user.id,
                                                           License.status == "active")).all()
        dists = db.scalars(select(Distribution).where(Distribution.version_id.in_(vids))
                           .order_by(Distribution.created_at.desc())).all() if vids else []
    return templates.TemplateResponse(request=request, name="downloads.html", context={
        "request": request, "user": user, "csrf": csrf_token(request), "dists": dists})

def _iter_range(path: Path, start: int, end: int):
    remaining = end - start + 1
    with open(path, "rb") as f:
        f.seek(start)
        while remaining > 0:
            block = f.read(min(1024 * 1024, remaining))
            if not block: break
            remaining -= len(block)
            yield block

@router.get("/downloads/{did}")
def download_file(did: int, request: Request, db: Session = Depends(get_db)):
    user = require_user(request, db)
    dist = db.get(Distribution, did)
    if not dist or not _allowed(db, user, dist):
        raise HTTPException(404)
    path = PRIVATE_DIR / dist.stored_name
    if not path.exists():
        raise HTTPException(410, "Файл отсутствует на сервере")
    size = path.stat().st_size
    dist.download_count += 1
    db.add(DownloadLog(user_id=user.id, distribution_id=dist.id))
    db.commit()
    disp = f"attachment; filename*=UTF-8''{quote(dist.filename)}"
    m = re.fullmatch(r"bytes=(\d*)-(\d*)", request.headers.get("range", "").strip())
    if m and (m.group(1) or m.group(2)):
        if m.group(1):
            start = int(m.group(1)); end = int(m.group(2)) if m.group(2) else size - 1
        else:
            start = max(0, size - int(m.group(2))); end = size - 1
        end = min(end, size - 1)
        if start >= size or start > end:
            raise HTTPException(416, headers={"Content-Range": f"bytes */{size}"})
        return StreamingResponse(_iter_range(path, start, end), status_code=206,
                                 media_type="application/octet-stream",
                                 headers={"Content-Range": f"bytes {start}-{end}/{size}",
                                          "Content-Length": str(end - start + 1),
                                          "Accept-Ranges": "bytes",
                                          "Content-Disposition": disp,
                                          "X-Content-Type-Options": "nosniff"})
    return FileResponse(path, media_type="application/octet-stream", filename=dist.filename,
                        headers={"Accept-Ranges": "bytes", "X-Content-Type-Options": "nosniff"})
