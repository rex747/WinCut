import os
import secrets
from decimal import Decimal, ROUND_HALF_UP
from contextlib import asynccontextmanager
from urllib.parse import quote, urlencode

from dotenv import load_dotenv, find_dotenv

from .catalog import seed_catalog
from . import mailer
from .uploads import router as uploads_router
from .downloads import router as downloads_router
from .marketing.router import router as marketing_router

from .schema_patch import ensure_schema

# Explicitly load .env before touching os.getenv
load_dotenv(find_dotenv(usecwd=True))

from fastapi import FastAPI, Request, Depends, Form, HTTPException
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from starlette.middleware.sessions import SessionMiddleware
from sqlalchemy.orm import Session
from sqlalchemy import select
from sqlalchemy.exc import OperationalError, SQLAlchemyError
from email_validator import validate_email, EmailNotValidError

from .database import Base, engine, get_db, SessionLocal, TEMPLATES_DIR, STATIC_DIR
from .models import User, SoftwareVersion, Order, License, SupportTicket
from .security import hash_password, verify_password, csrf_token, verify_csrf

SECRET = os.getenv("APP_SECRET", "")
if len(SECRET) < 32:
    raise RuntimeError("APP_SECRET must be set to a random value of at least 32 characters")

BTC_ADDRESS = os.getenv("BTC_ADDRESS", "").strip()
BTC_FIXED_RATE_EUR = os.getenv("BTC_FIXED_RATE_EUR", "").strip()
APP_BASE_URL = os.getenv("APP_BASE_URL", "http://127.0.0.1:8080")


def _btc_amount_for_eur(amount_eur: Decimal) -> str:
    if not BTC_FIXED_RATE_EUR:
        return ""
    try:
        rate = Decimal(BTC_FIXED_RATE_EUR)
        if rate <= 0:
            return ""
        btc = (amount_eur / rate).quantize(Decimal("0.00000001"), rounding=ROUND_HALF_UP)
        return format(btc, "f")
    except Exception:
        return ""


def _btc_uri(address: str, amount_btc: str, order_id: int) -> str:
    """BIP-21 URI for wallet apps / QR codes."""
    params = {"label": f"WinCut Order #{order_id}"}
    if amount_btc:
        params["amount"] = amount_btc
    return f"bitcoin:{address}?{urlencode(params)}"


@asynccontextmanager
async def lifespan(app: FastAPI):
    # ---- friendly DB connectivity check -------------------------------
    try:
        with engine.connect() as _conn:
            pass
    except OperationalError as exc:
        # Show a short, actionable message instead of a 200-line traceback.
        from .database import DATABASE_URL as _db_url
        # hide password in the printed URL
        safe = _db_url
        try:
            from urllib.parse import urlsplit, urlunsplit
            p = urlsplit(safe)
            if p.password:
                netloc = p.netloc.replace(p.password, "***")
                safe = urlunsplit(p._replace(netloc=netloc))
        except Exception:
            pass
        raise RuntimeError(
            "\n"
            "============================================================\n"
            " Не удалось подключиться к PostgreSQL\n"
            f" DATABASE_URL = {safe}\n"
            f" Причина: {exc.orig}\n"
            "\n"
            " Проверьте:\n"
            "  1) Сервис PostgreSQL запущен (Get-Service *postgres*)\n"
            "  2) Роль и БД созданы:\n"
            "       CREATE USER wincut_user WITH PASSWORD '...';\n"
            "       CREATE DATABASE wincut_portal OWNER wincut_user;\n"
            "  3) Пароль в .env совпадает с паролем в БД\n"
            "  4) В пароле нет символов @ : / ? (или они URL-энкоднуты)\n"
            "============================================================\n"
        ) from exc

    Base.metadata.create_all(bind=engine)
    ensure_schema()
    with SessionLocal() as db:
        seed_catalog(db)

        admin_email = os.getenv("ADMIN_EMAIL")
        admin_password = os.getenv("ADMIN_PASSWORD")
        if (admin_email and admin_password and
                not db.scalar(select(User).where(User.email == admin_email.lower()))):
            db.add(User(email=admin_email.lower(), full_name="Администратор",
                        password_hash=hash_password(admin_password), role="admin"))
        db.commit()
        mailer.start()

    yield


app = FastAPI(title="WinCut License Portal", lifespan=lifespan)
app.add_middleware(
    SessionMiddleware,
    secret_key=SECRET,
    same_site="lax",
    https_only=os.getenv("COOKIE_SECURE", "false").lower() == "true",
    max_age=60 * 60 * 24 * 14,
)
app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")
templates = Jinja2Templates(directory=str(TEMPLATES_DIR))

app.include_router(uploads_router)
app.include_router(downloads_router)
app.include_router(marketing_router)


def current_user(request: Request, db: Session) -> User | None:
    uid = request.session.get("user_id")
    if not uid:
        return None
    user = db.get(User, uid)
    if not user or not user.is_active:
        return None
    return user


def require_user(request: Request, db: Session) -> User:
    user = current_user(request, db)
    if not user:
        next_url = request.url.path
        if request.url.query:
            next_url += "?" + request.url.query
        # 303 + Location is followed by browsers; body is ignored.
        raise HTTPException(status_code=303,
                            headers={"Location": f"/login?next={quote(next_url, safe='')}"})
    return user


def page(request: Request, name: str, **context):
    context.setdefault("request", request)
    context.setdefault("csrf", csrf_token(request))
    context.setdefault("user", None)
    return templates.TemplateResponse(request=request, name=name, context=context)


# ---------------------------------------------------------------------------
# Public
# ---------------------------------------------------------------------------

@app.get("/", response_class=HTMLResponse)
def home(request: Request, db: Session = Depends(get_db)):
    user = current_user(request, db)
    versions = db.scalars(
    select(SoftwareVersion).where(SoftwareVersion.is_available.is_(True))
    .order_by(SoftwareVersion.family, SoftwareVersion.sort_order)).all()
    reviews = [
        ("Опыт покупки. Владимир.",
         "Наше производство приобрело лицензию на ПО WinCut, после чего, станки получили полный функционал без ограничений.",
         "Благодарим за оперативное и качественное решение!"),
        ("Опыт эксплуатации. Сергей",
         "Два месяца назад приобрели лицензию на один из станков. Рабатает без нареканий, поэтому, приобрели лицензию и на два других станка.",
         "Рекомендую!"),
        ("Сервис и поддержка. Роман.",
         "В связи с отсутствием технического специалиста на предприятии, удаленно подключились и настроили лицензию.",
         "Поддержка - на высоте, спасибо!"),
    ]
    return templates.TemplateResponse(request=request, name="home.html", context={
        "request": request, "user": user, "csrf": csrf_token(request),
        "versions": versions, "reviews": reviews,
    })


@app.get("/access")
def access(request: Request, db: Session = Depends(get_db)):
    if current_user(request, db):
        return RedirectResponse("/account", status_code=303)
    return page(request, "access.html")


@app.get("/register", response_class=HTMLResponse)
def register_page(request: Request, db: Session = Depends(get_db), next: str = "/account"):
    if current_user(request, db):
        return RedirectResponse("/account", status_code=303)
    safe_next = next if next.startswith("/") and not next.startswith("//") else "/account"
    return page(request, "register.html", error=None, next=safe_next)


@app.post("/register")
def register(request: Request, db: Session = Depends(get_db),
             full_name: str = Form(...), email: str = Form(...),
             password: str = Form(...), csrf: str = Form(...),
             next: str = Form("/account")):
    verify_csrf(request, csrf)
    full_name = full_name.strip()
    try:
        email = validate_email(email.strip(), check_deliverability=False).normalized.lower()
    except EmailNotValidError:
        return page(request, "register.html",
                    error="Укажите корректный адрес электронной почты.", next=next)
    if len(full_name) < 2 or len(password) < 12:
        return page(request, "register.html",
                    error="Имя должно содержать минимум 2 символа, пароль — минимум 12.",
                    next=next)
    if db.scalar(select(User).where(User.email == email)):
        return page(request, "register.html",
                    error="Аккаунт с таким email уже существует.", next=next)
    user = User(email=email, full_name=full_name, password_hash=hash_password(password))
    db.add(user); db.commit(); db.refresh(user)
    request.session.clear()
    request.session["user_id"] = user.id
    safe_next = next if next.startswith("/") and not next.startswith("//") else "/account"
    mailer.notify("Новый клиент", f"{user.email} · {user.full_name}")
    return RedirectResponse(safe_next, status_code=303)


@app.get("/login", response_class=HTMLResponse)
def login_page(request: Request, db: Session = Depends(get_db), next: str = "/account"):
    if current_user(request, db):
        return RedirectResponse("/account", status_code=303)
    safe_next = next if next.startswith("/") and not next.startswith("//") else "/account"
    return page(request, "login.html", error=None, next=safe_next)


@app.post("/login")
def login(request: Request, db: Session = Depends(get_db),
          email: str = Form(...), password: str = Form(...),
          csrf: str = Form(...), next: str = Form("/account")):
    verify_csrf(request, csrf)
    user = db.scalar(select(User).where(User.email == email.strip().lower()))
    if not user or not user.is_active or not verify_password(password, user.password_hash):
        return page(request, "login.html", error="Неверный email или пароль.", next=next)
    request.session.clear()
    request.session["user_id"] = user.id
    safe_next = next if next.startswith("/") and not next.startswith("//") else "/account"
    return RedirectResponse(safe_next, status_code=303)


@app.post("/logout")
def logout(request: Request, csrf: str = Form(...)):
    verify_csrf(request, csrf)
    request.session.clear()
    return RedirectResponse("/", status_code=303)


# ---------------------------------------------------------------------------
# Account / profile
# ---------------------------------------------------------------------------

@app.get("/account", response_class=HTMLResponse)
def account(request: Request, db: Session = Depends(get_db)):
    user = require_user(request, db)
    orders = db.scalars(select(Order).where(Order.user_id == user.id)
                        .order_by(Order.created_at.desc())).all()
    licenses = db.scalars(select(License).where(License.user_id == user.id)
                          .order_by(License.issued_at.desc())).all()
    tickets = db.scalars(select(SupportTicket).where(SupportTicket.user_id == user.id)
                         .order_by(SupportTicket.updated_at.desc())).all()
    return templates.TemplateResponse(request=request, name="account.html", context={
        "request": request, "user": user, "csrf": csrf_token(request),
        "orders": orders, "licenses": licenses, "tickets": tickets,
    })


def _render_profile(request, user, error=None, success=None):
    return templates.TemplateResponse(request=request, name="profile.html", context={
        "request": request, "user": user, "csrf": csrf_token(request),
        "error": error, "success": success,
    })


@app.get("/profile", response_class=HTMLResponse)
def profile_page(request: Request, db: Session = Depends(get_db)):
    user = require_user(request, db)
    return _render_profile(request, user)


@app.post("/profile")
def profile_update(request: Request, db: Session = Depends(get_db),
                   full_name: str = Form(...), current_password: str = Form(""),
                   new_password: str = Form(""), csrf: str = Form(...)):
    user = require_user(request, db)
    verify_csrf(request, csrf)

    full_name = full_name.strip()
    # --- validate everything first, mutate only on success (fixes #4) ---
    if len(full_name) < 2:
        return _render_profile(request, user, error="Имя слишком короткое.")
    if new_password:
        if len(new_password) < 12:
            return _render_profile(request, user,
                                   error="Новый пароль должен быть не короче 12 символов.")
        if not verify_password(current_password, user.password_hash):
            return _render_profile(request, user, error="Текущий пароль указан неверно.")

    user.full_name = full_name
    if new_password:
        user.password_hash = hash_password(new_password)
    db.commit()
    return _render_profile(request, user, success="Данные профиля обновлены.")


# ---------------------------------------------------------------------------
# Purchase / orders / bitcoin
# ---------------------------------------------------------------------------

@app.get("/purchase", response_class=HTMLResponse)
def purchase_page(request: Request, db: Session = Depends(get_db)):
    user = require_user(request, db)
    versions = db.scalars(
    select(SoftwareVersion).where(SoftwareVersion.is_available.is_(True))
    .order_by(SoftwareVersion.family, SoftwareVersion.sort_order)).all()
    return templates.TemplateResponse(request=request, name="purchase.html", context={
        "request": request, "user": user, "csrf": csrf_token(request),
        "versions": versions, "error": None, "btc_configured": bool(BTC_ADDRESS),
    })


@app.post("/purchase")
def purchase(request: Request, db: Session = Depends(get_db),
             version_id: int = Form(...), machine_details: str = Form(""),
             csrf: str = Form(...)):
    user = require_user(request, db)
    verify_csrf(request, csrf)
    version = db.get(SoftwareVersion, version_id)
    if not version or not version.is_available:
        raise HTTPException(404, "Версия недоступна")
    if not BTC_ADDRESS:
        raise HTTPException(503,
            "Оплата Bitcoin временно не настроена. Укажите BTC_ADDRESS в конфигурации сервера.")
    amount = Decimal(version.price)
    btc_amt = _btc_amount_for_eur(amount)
    order = Order(user_id=user.id, version_id=version.id, amount=amount,
                  status="pending_payment",
                  machine_details=(machine_details or "").strip(),
                  btc_amount=btc_amt, btc_address=BTC_ADDRESS)
    db.add(order);
    db.commit();
    db.refresh(order)
    mailer.notify(f"Новый заказ #{order.id}", f"{user.email}\n{version.name}\n{amount} EUR\nBTC: {btc_amt or 'по курсу'}\nОборудование: {order.machine_details}")
    return RedirectResponse(f"/orders/{order.id}", status_code=303)


@app.get("/orders/{order_id}", response_class=HTMLResponse)
def order_detail(order_id: int, request: Request, db: Session = Depends(get_db)):
    user = require_user(request, db)
    order = db.scalar(select(Order).where(Order.id == order_id, Order.user_id == user.id))
    if not order:
        raise HTTPException(404)
    address = order.btc_address or BTC_ADDRESS
    return templates.TemplateResponse(request=request, name="order.html", context={
        "request": request, "user": user, "csrf": csrf_token(request),
        "order": order,
        "btc_address": address,
        "btc_uri": _btc_uri(address, order.btc_amount, order.id) if address else "",
        # PRG flag (fix #5)
        "success": ("TXID сохранён. Ожидайте проверки поступления администратором."
                    if request.query_params.get("saved") == "1" else None),
        "error": None,
    })


@app.post("/orders/{order_id}/txid")
def submit_txid(order_id: int, request: Request, db: Session = Depends(get_db),
                btc_txid: str = Form(...), payment_note: str = Form(""),
                csrf: str = Form(...)):
    user = require_user(request, db)
    verify_csrf(request, csrf)
    order = db.scalar(select(Order).where(Order.id == order_id, Order.user_id == user.id))
    if not order:
        raise HTTPException(404)
    if order.status not in {"pending_payment", "payment_submitted"}:
        raise HTTPException(400, "Статус заказа не допускает изменение TXID.")
    txid = (btc_txid or "").strip()
    if len(txid) < 8 or len(txid) > 120:
        address = order.btc_address or BTC_ADDRESS
        return templates.TemplateResponse(request=request, name="order.html", context={
            "request": request, "user": user, "csrf": csrf_token(request),
            "order": order, "btc_address": address,
            "btc_uri": _btc_uri(address, order.btc_amount, order.id) if address else "",
            "error": "Укажите корректный идентификатор транзакции Bitcoin (TXID).",
            "success": None,
        })
    order.btc_txid = txid
    order.payment_note = (payment_note or "").strip()
    order.status = "payment_submitted"
    db.commit()
    mailer.notify(f"TXID по заказу #{order.id}", f"{user.email}\nTXID: {txid}\nПроверка: https://mempool.space/tx/{txid}")
    return RedirectResponse(f"/orders/{order.id}?saved=1", status_code=303)


# ---------------------------------------------------------------------------
# Support
# ---------------------------------------------------------------------------

@app.get("/support", response_class=HTMLResponse)
def support_page(request: Request, db: Session = Depends(get_db)):
    user = require_user(request, db)
    tickets = db.scalars(select(SupportTicket)
                         .where(SupportTicket.user_id == user.id)
                         .order_by(SupportTicket.created_at.desc())).all()
    return templates.TemplateResponse(request=request, name="support.html", context={
        "request": request, "user": user, "csrf": csrf_token(request), "tickets": tickets,
    })


@app.post("/support")
def support_create(request: Request, db: Session = Depends(get_db),
                   subject: str = Form(...), message: str = Form(...),
                   csrf: str = Form(...)):
    user = require_user(request, db)
    verify_csrf(request, csrf)
    if len(subject.strip()) < 4 or len(message.strip()) < 10:
        raise HTTPException(400, "Заполните тему и подробное описание обращения.")
    db.add(SupportTicket(user_id=user.id, subject=subject.strip(), message=message.strip()))
    db.commit()
    mailer.notify("Новое обращение в поддержку", f"{user.email}\n{subject}\n{message}")
    return RedirectResponse("/support", status_code=303)


# ---------------------------------------------------------------------------
# Staff
# ---------------------------------------------------------------------------

@app.get("/staff", response_class=HTMLResponse)
def staff(request: Request, db: Session = Depends(get_db)):
    user = require_user(request, db)
    if user.role != "admin":
        raise HTTPException(403)
    tickets = db.scalars(select(SupportTicket).order_by(SupportTicket.updated_at.desc())).all()
    orders = db.scalars(select(Order).order_by(Order.created_at.desc())).all()
    return templates.TemplateResponse(request=request, name="staff.html", context={
        "request": request, "user": user, "csrf": csrf_token(request),
        "tickets": tickets, "orders": orders,
    })


@app.post("/staff/ticket/{ticket_id}")
def staff_ticket(ticket_id: int, request: Request, db: Session = Depends(get_db),
                 status: str = Form(...), response_text: str = Form(""),
                 csrf: str = Form(...)):
    user = require_user(request, db)
    if user.role != "admin":
        raise HTTPException(403)
    verify_csrf(request, csrf)
    if status not in {"open", "in_progress", "answered", "closed"}:
        raise HTTPException(400)
    ticket = db.get(SupportTicket, ticket_id)
    if not ticket:
        raise HTTPException(404)
    ticket.status = status
    ticket.staff_response = response_text.strip()
    db.commit()
    return RedirectResponse("/staff", status_code=303)


@app.post("/staff/order/{order_id}/mark-paid")
def mark_order_paid(order_id: int, request: Request, db: Session = Depends(get_db),
                    csrf: str = Form(...)):
    user = require_user(request, db)
    if user.role != "admin":
        raise HTTPException(403)
    verify_csrf(request, csrf)
    order = db.get(Order, order_id)
    if not order:
        raise HTTPException(404)
    if order.status not in {"pending_payment", "payment_submitted"}:
        raise HTTPException(400, "Заказ не ожидает оплаты.")
    # Operator MUST verify the BTC payment in a block explorer BEFORE clicking this.
    order.status = "paid"
    db.commit()
    mailer.notify(f"Оплата подтверждена #{order.id}", f"Админ: {user.email}")
    return RedirectResponse("/staff", status_code=303)


@app.post("/staff/order/{order_id}/issue")
def issue_license(order_id: int, request: Request, db: Session = Depends(get_db),
                  csrf: str = Form(...)):
    user = require_user(request, db)
    if user.role != "admin":
        raise HTTPException(403)
    verify_csrf(request, csrf)
    order = db.get(Order, order_id)
    if not order:
        raise HTTPException(404)
    if order.status != "paid":
        raise HTTPException(400, "Сначала подтвердите оплату заказа.")
    existing = db.scalar(select(License).where(License.order_id == order.id))
    if not existing:
        db.add(License(user_id=order.user_id, order_id=order.id,
                       version_id=order.version_id,
                       license_code="WC-" + secrets.token_urlsafe(24)))
    order.status = "fulfilled"
    db.commit()
    mailer.notify(f"Лицензия выдана #{order.id}", f"Клиент ID {order.user_id}, версия ID {order.version_id}")
    return RedirectResponse("/staff", status_code=303)


@app.get("/health")
def health():
    return {"status": "ok", "btc_configured": bool(BTC_ADDRESS)}


# ---------------------------------------------------------------------------
# Direct execution: `python -m app.main` (from project root) — or use run.py
# ---------------------------------------------------------------------------
if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host=os.getenv("HOST", "127.0.0.1"),
                port=int(os.getenv("PORT", "8080")), log_level="info")
