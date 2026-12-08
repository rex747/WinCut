from urllib.parse import quote
from fastapi import Request, HTTPException
from sqlalchemy.orm import Session
from .models import User

def current_user(request: Request, db: Session) -> User | None:
    uid = request.session.get("user_id")
    if not uid:
        return None
    user = db.get(User, uid)
    return user if user and user.is_active else None

def require_user(request: Request, db: Session) -> User:
    user = current_user(request, db)
    if not user:
        nxt = request.url.path + ("?" + request.url.query if request.url.query else "")
        raise HTTPException(303, headers={"Location": f"/login?next={quote(nxt, safe='')}"})
    return user

def require_admin(request: Request, db: Session) -> User:
    user = require_user(request, db)
    if user.role != "admin":
        raise HTTPException(403)
    return user
