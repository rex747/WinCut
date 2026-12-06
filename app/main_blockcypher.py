import os
import secrets
import logging
from decimal import Decimal, ROUND_HALF_UP, ROUND_DOWN
from contextlib import asynccontextmanager
from urllib.parse import quote, urlsplit, urlunsplit

from dotenv import load_dotenv, find_dotenv

# Загрузка .env до любых os.getenv
load_dotenv(find_dotenv(usecwd=True))

import httpx
from fastapi import FastAPI, Request, Depends, Form, HTTPException
from fastapi.responses import HTMLResponse, RedirectResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from starlette.middleware.sessions import SessionMiddleware
from sqlalchemy.orm import Session
from sqlalchemy import select, update
from sqlalchemy.exc import OperationalError
from email_validator import validate_email, EmailNotValidError

from .database import Base, engine, get_db, SessionLocal, TEMPLATES_DIR, STATIC_DIR, DATABASE_URL
from .models import User, SoftwareVersion, Order, License, SupportTicket
from .security import hash_password, verify_password, csrf_token, verify_csrf

logger = logging.getLogger("wincut")

# ---------------------------------------------------------------------------
# Конфигурация
# ---------------------------------------------------------------------------
SECRET = os.getenv("APP_SECRET", "")
if len(SECRET) < 32:
    raise RuntimeError("APP_SECRET must be set to a random value of at least 32 characters")

# Постоянный кошелёк продавца (destination для Address Forwarding)
BTC_ADDRESS = os.getenv("BTC_ADDRESS", "").strip()
# Фиксированный курс EUR→BTC (если нет — сумма в BTC на странице может быть пустой)
BTC_FIXED_RATE_EUR = os.getenv("BTC_FIXED_RATE_EUR", "").strip()
APP_BASE_URL = os.getenv("APP_BASE_URL", "http://127.0.0.1:8080").rstrip("/")

# BlockCypher
# Документация: https://www.blockcypher.com/dev/bitcoin/
BLOCKCYPHER_TOKEN = os.getenv("BLOCKCYPHER_TOKEN", "").strip()
# main | test3  (test3 = Bitcoin Testnet)
BLOCKCYPHER_COIN = os.getenv("BLOCKCYPHER_COIN", "btc").strip().lower() or "btc"
BLOCKCYPHER_CHAIN = os.getenv("BLOCKCYPHER_CHAIN", "main").strip().lower() or "main"
# Сколько подтверждений считаем достаточной для status=paid
BTC_MIN_CONFIRMATIONS = int(os.getenv("BTC_MIN_CONFIRMATIONS", "1"))
# Допуск при сверке суммы (сатоши), на случай пыли/округления
BTC_AMOUNT_TOLERANCE_SAT = int(os.getenv("BTC_AMOUNT_TOLERANCE_SAT", "0"))

BC_API = f"https://api.blockcypher.com/v1/{BLOCKCYPHER_COIN}/{BLOCKCYPHER_CHAIN}"


# ---------------------------------------------------------------------------
# BlockCypher helpers
# ---------------------------------------------------------------------------

def _bc_params() -> dict:
    """Query-параметры с токеном (если задан)."""
    return {"token": BLOCKCYPHER_TOKEN} if BLOCKCYPHER_TOKEN else {}


def _btc_amount_for_eur(amount_eur: Decimal) -> str:
    """EUR → BTC строка с 8 знаками по фиксированному курсу из .env."""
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


def _btc_to_satoshi(amount_btc: str) -> int:
    """BTC decimal string → satoshi int."""
    if not amount_btc:
        return 0
    return int((Decimal(amount_btc) * Decimal("100000000")).to_integral_value(rounding=ROUND_DOWN))


def _satoshi_to_btc_str(sats: int) -> str:
    return format((Decimal(sats) / Decimal("100000000")).quantize(Decimal("0.00000001")), "f")


def _btc_uri(address: str, amount_btc: str, order_id: int) -> str:
    """
    BIP-21 URI для кошельков и QR.
    amount — BTC с точкой; label/message через quote (пробел = %20, не +).
    """
    if not address:
        return ""
    parts = [f"bitcoin:{address}"]
    q = []
    if amount_btc:
        q.append(f"amount={amount_btc}")
    q.append(f"label={quote(f'WinCut Order #{order_id}')}")
    q.append(f"message={quote(f'License order {order_id}')}")
    return parts[0] + "?" + "&".join(q)


def blockcypher_create_forward(destination: str, callback_url: str | None) -> dict:
    """
    Создаёт Address Forwarding.
    POST /v1/{coin}/{chain}/forwards?token=...
    Возвращает dict с input_address, id, destination, ...
    """
    if not BLOCKCYPHER_TOKEN:
        raise HTTPException(
            503,
            "BlockCypher не настроен: укажите BLOCKCYPHER_TOKEN в .env",
        )
    if not destination:
        raise HTTPException(503, "BTC_ADDRESS (destination) не задан")

    payload: dict = {"destination": destination}
    # callback только для публичного HTTPS; иначе BlockCypher не достучится
    if callback_url and callback_url.startswith("https://"):
        payload["callback_url"] = callback_url
        payload["enable_confirmations"] = True

    url = f"{BC_API}/forwards"
    try:
        with httpx.Client(timeout=30.0) as client:
            r = client.post(url, params=_bc_params(), json=payload)
    except httpx.HTTPError as exc:
        logger.exception("BlockCypher forward network error")
        raise HTTPException(502, f"BlockCypher недоступен: {exc}") from exc

    try:
        data = r.json()
    except Exception as exc:
        raise HTTPException(502, f"BlockCypher вернул не-JSON ({r.status_code})") from exc

    if r.status_code >= 400:
        err = data.get("error") or data.get("message") or str(data)
        # частые причины: неверный token, лимит, невалидный destination
        raise HTTPException(502, f"BlockCypher forward error ({r.status_code}): {err}")

    input_address = (data.get("input_address") or "").strip()
    forward_id = (data.get("id") or "").strip()
    if not input_address or not forward_id:
        raise HTTPException(502, f"BlockCypher не вернул input_address/id: {data}")

    return data


def blockcypher_address_balance(address: str) -> dict:
    """
    GET /addrs/{address}/balance
    Поля: balance, total_received, total_sent, n_tx, unconfirmed_balance, ...
    Суммы в satoshi.
    """
    url = f"{BC_API}/addrs/{address}/balance"
    try:
        with httpx.Client(timeout=25.0) as client:
            r = client.get(url, params=_bc_params())
    except httpx.HTTPError as exc:
        raise HTTPException(502, f"BlockCypher balance error: {exc}") from exc
    try:
        data = r.json()
    except Exception as exc:
        raise HTTPException(502, f"BlockCypher balance non-JSON ({r.status_code})") from exc
    if r.status_code >= 400:
        err = data.get("error") or str(data)
        raise HTTPException(502, f"BlockCypher balance ({r.status_code}): {err}")
    return data


def blockcypher_address_full(address: str) -> dict:
    """GET /addrs/{address} — баланс + список txrefs (для txid)."""
    url = f"{BC_API}/addrs/{address}"
    try:
        with httpx.Client(timeout=25.0) as client:
            r = client.get(url, params={**_bc_params(), "limit": 10})
    except httpx.HTTPError as exc:
        raise HTTPException(502, f"BlockCypher addr error: {exc}") from exc
    try:
        data = r.json()
    except Exception as exc:
        raise HTTPException(502, f"BlockCypher addr non-JSON ({r.status_code})") from exc
    if r.status_code >= 400:
        err = data.get("error") or str(data)
        raise HTTPException(502, f"BlockCypher addr ({r.status_code}): {err}")
    return data


def _mark_order_paid_safe(db: Session, order_id: int, txid: str = "") -> bool:
    """
    Атомарно переводит заказ в paid, только если он ещё ждёт оплату.
    Защита от гонки: два одновременных callback/check не выставят paid дважды
    и не перезапишут fulfilled.
    Возвращает True, если статус реально изменился на paid.
    """
    values = {"status": "paid"}
    if txid:
        values["btc_txid"] = txid
    result = db.execute(
        update(Order)
        .where(
            Order.id == order_id,
            Order.status.in_(["pending_payment", "payment_submitted"]),
        )
        .values(**values)
    )
    db.commit()
    return (result.rowcount or 0) > 0


def _mark_payment_submitted_safe(db: Session, order_id: int, txid: str = "") -> bool:
    """pending_payment → payment_submitted (идемпотентно)."""
    values = {"status": "payment_submitted"}
    if txid:
        values["btc_txid"] = txid
    result = db.execute(
        update(Order)
        .where(Order.id == order_id, Order.status == "pending_payment")
        .values(**values)
    )
    db.commit()
    return (result.rowcount or 0) > 0


def _evaluate_incoming_payment(order: Order, db: Session) -> tuple[str, str | None]:
    """
    Проверяет input_address заказа через BlockCypher.
    Возвращает (message, level) где level = success|error|None.
    При достаточной сумме обновляет статус (race-safe).
    """
    address = (order.btc_address or "").strip()
    if not address:
        return "У заказа нет Bitcoin-адреса для оплаты.", "error"

    try:
        bal = blockcypher_address_balance(address)
    except HTTPException as exc:
        return str(exc.detail), "error"

    total_received = int(bal.get("total_received") or 0)
    unconfirmed = int(bal.get("unconfirmed_balance") or 0)
    # unconfirmed_balance может быть отрицательным при исходящих; для receive смотрим total + unconfirmed
    incoming_unconfirmed = max(0, unconfirmed)

    expected_sats = _btc_to_satoshi(order.btc_amount) if order.btc_amount else 0
    tol = BTC_AMOUNT_TOLERANCE_SAT

    # Без ожидаемой суммы — любой положительный receive считаем сигналом
    enough_confirmed = (
        total_received >= expected_sats - tol if expected_sats > 0 else total_received > 0
    )
    enough_with_mempool = (
        (total_received + incoming_unconfirmed) >= expected_sats - tol
        if expected_sats > 0
        else (total_received + incoming_unconfirmed) > 0
    )

    # Достаём txid из полного адреса (последний incoming)
    txid = (order.btc_txid or "").strip()
    if not txid:
        try:
            full = blockcypher_address_full(address)
            for ref in full.get("txrefs") or []:
                # tx_output_n >= 0 — output (получение)
                if int(ref.get("tx_output_n", -1)) >= 0 and int(ref.get("value") or 0) > 0:
                    txid = (ref.get("tx_hash") or "").strip()
                    if txid:
                        break
            if not txid:
                for ref in full.get("unconfirmed_txrefs") or []:
                    if int(ref.get("tx_output_n", -1)) >= 0 and int(ref.get("value") or 0) > 0:
                        txid = (ref.get("tx_hash") or "").strip()
                        if txid:
                            break
        except HTTPException:
            pass

    if enough_confirmed:
        # total_received учитывает только confirmed outputs
        changed = _mark_order_paid_safe(db, order.id, txid=txid)
        db.refresh(order)
        if changed:
            return (
                f"Оплата подтверждена в блокчейне "
                f"(получено {_satoshi_to_btc_str(total_received)} BTC). Заказ: paid.",
                "success",
            )
        return f"Заказ уже в статусе «{order.status}».", "success"

    if enough_with_mempool:
        _mark_payment_submitted_safe(db, order.id, txid=txid)
        db.refresh(order)
        return (
            f"Платёж виден в mempool "
            f"(~{_satoshi_to_btc_str(total_received + incoming_unconfirmed)} BTC), "
            f"ожидаются подтверждения. Статус: {order.status}.",
            "success",
        )

    recv_btc = _satoshi_to_btc_str(total_received + incoming_unconfirmed)
    need = order.btc_amount or "(любая сумма)"
    return (
        f"Пока получено {recv_btc} BTC, ожидается {need} BTC на адрес {address}. "
        f"Подождите и нажмите «Проверить оплату» снова.",
        "error",
    )


# ---------------------------------------------------------------------------
# Lifespan
# ---------------------------------------------------------------------------

@asynccontextmanager
async def lifespan(app: FastAPI):
    try:
        with engine.connect() as _conn:
            pass
    except OperationalError as exc:
        safe = DATABASE_URL
        try:
            p = urlsplit(safe)
            if p.password:
                netloc = p.netloc.replace(p.password, "***")
                safe = urlunsplit(p._replace(netloc=netloc))
        except Exception:
            pass
        raise RuntimeError(
            "\n============================================================\n"
            " Не удалось подключиться к PostgreSQL\n"
            f" DATABASE_URL = {safe}\n"
            f" Причина: {exc.orig}\n"
            "============================================================\n"
        ) from exc

    Base.metadata.create_all(bind=engine)

    # Мягкая миграция: колонка blockcypher_forward_id (create_all не добавляет колонки)
    try:
        with engine.begin() as conn:
            conn.exec_driver_sql(
                "ALTER TABLE orders ADD COLUMN IF NOT EXISTS "
                "blockcypher_forward_id VARCHAR(64) DEFAULT ''"
            )
    except Exception as exc:
        logger.warning("Не удалось добавить blockcypher_forward_id (возможно, уже есть): %s", exc)

    with SessionLocal() as db:
        if db.scalar(select(SoftwareVersion).limit(1)) is None:
            db.add_all(
                [
                    SoftwareVersion(
                        name="WinCut 12",
                        description="Лицензия для указанной версии ПО.",
                        price=Decimal("1200.00"),
                    ),
                    SoftwareVersion(
                        name="WinCut Plus",
                        description="Лицензия для указанной редакции ПО.",
                        price=Decimal("1800.00"),
                    ),
                    SoftwareVersion(
                        name="Последующая версия",
                        description="Запрос на лицензию для более новой версии.",
                        price=Decimal("900.00"),
                    ),
                ]
            )
        admin_email = os.getenv("ADMIN_EMAIL")
        admin_password = os.getenv("ADMIN_PASSWORD")
        if (
            admin_email
            and admin_password
            and not db.scalar(select(User).where(User.email == admin_email.lower()))
        ):
            db.add(
                User(
                    email=admin_email.lower(),
                    full_name="Администратор",
                    password_hash=hash_password(admin_password),
                    role="admin",
                )
            )
        db.commit()

    if not BLOCKCYPHER_TOKEN:
        logger.warning("BLOCKCYPHER_TOKEN не задан — создание заказов с BTC будет недоступно")
    if not BTC_ADDRESS:
        logger.warning("BTC_ADDRESS не задан — destination для forwarding отсутствует")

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
        raise HTTPException(
            status_code=303,
            headers={"Location": f"/login?next={quote(next_url, safe='')}"},
        )
    return user


def page(request: Request, name: str, **context):
    context.setdefault("request", request)
    context.setdefault("csrf", csrf_token(request))
    context.setdefault("user", None)
    return templates.TemplateResponse(request=request, name=name, context=context)


def _order_ctx(request, user, order, error=None, success=None):
    address = order.btc_address or ""
    return {
        "request": request,
        "user": user,
        "csrf": csrf_token(request),
        "order": order,
        "btc_address": address,
        "btc_uri": _btc_uri(address, order.btc_amount, order.id) if address else "",
        "error": error,
        "success": success,
        "blockcypher_enabled": bool(BLOCKCYPHER_TOKEN and BTC_ADDRESS),
    }


# ---------------------------------------------------------------------------
# Public
# ---------------------------------------------------------------------------

@app.get("/", response_class=HTMLResponse)
def home(request: Request, db: Session = Depends(get_db)):
    user = current_user(request, db)
    versions = db.scalars(
        select(SoftwareVersion).where(SoftwareVersion.is_available.is_(True))
    ).all()
    reviews = [
        (
            "Опыт покупки. Владимир.",
            "Наше производство приобрело лицензию на ПО WinCut, после чего станки получили полный функционал.",
            "Благодарим за оперативное решение!",
        ),
        (
            "Опыт эксплуатации. Сергей",
            "Приобрели лицензию на один станок, затем ещё на два. Работает без нареканий.",
            "Рекомендую!",
        ),
        (
            "Сервис и поддержка. Роман.",
            "Удалённо подключились и настроили лицензию при отсутствии специалиста на месте.",
            "Поддержка на высоте!",
        ),
    ]
    return templates.TemplateResponse(
        request=request,
        name="home.html",
        context={
            "request": request,
            "user": user,
            "csrf": csrf_token(request),
            "versions": versions,
            "reviews": reviews,
        },
    )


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
def register(
    request: Request,
    db: Session = Depends(get_db),
    full_name: str = Form(...),
    email: str = Form(...),
    password: str = Form(...),
    csrf: str = Form(...),
    next: str = Form("/account"),
):
    verify_csrf(request, csrf)
    full_name = full_name.strip()
    try:
        email = validate_email(email.strip(), check_deliverability=False).normalized.lower()
    except EmailNotValidError:
        return page(
            request, "register.html", error="Укажите корректный адрес электронной почты.", next=next
        )
    if len(full_name) < 2 or len(password) < 12:
        return page(
            request,
            "register.html",
            error="Имя — минимум 2 символа, пароль — минимум 12.",
            next=next,
        )
    if db.scalar(select(User).where(User.email == email)):
        return page(request, "register.html", error="Аккаунт с таким email уже существует.", next=next)
    user = User(email=email, full_name=full_name, password_hash=hash_password(password))
    db.add(user)
    db.commit()
    db.refresh(user)
    request.session.clear()
    request.session["user_id"] = user.id
    safe_next = next if next.startswith("/") and not next.startswith("//") else "/account"
    return RedirectResponse(safe_next, status_code=303)


@app.get("/login", response_class=HTMLResponse)
def login_page(request: Request, db: Session = Depends(get_db), next: str = "/account"):
    if current_user(request, db):
        return RedirectResponse("/account", status_code=303)
    safe_next = next if next.startswith("/") and not next.startswith("//") else "/account"
    return page(request, "login.html", error=None, next=safe_next)


@app.post("/login")
def login(
    request: Request,
    db: Session = Depends(get_db),
    email: str = Form(...),
    password: str = Form(...),
    csrf: str = Form(...),
    next: str = Form("/account"),
):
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
    orders = db.scalars(
        select(Order).where(Order.user_id == user.id).order_by(Order.created_at.desc())
    ).all()
    licenses = db.scalars(
        select(License).where(License.user_id == user.id).order_by(License.issued_at.desc())
    ).all()
    tickets = db.scalars(
        select(SupportTicket)
        .where(SupportTicket.user_id == user.id)
        .order_by(SupportTicket.updated_at.desc())
    ).all()
    return templates.TemplateResponse(
        request=request,
        name="account.html",
        context={
            "request": request,
            "user": user,
            "csrf": csrf_token(request),
            "orders": orders,
            "licenses": licenses,
            "tickets": tickets,
        },
    )


def _render_profile(request, user, error=None, success=None):
    return templates.TemplateResponse(
        request=request,
        name="profile.html",
        context={
            "request": request,
            "user": user,
            "csrf": csrf_token(request),
            "error": error,
            "success": success,
        },
    )


@app.get("/profile", response_class=HTMLResponse)
def profile_page(request: Request, db: Session = Depends(get_db)):
    return _render_profile(request, require_user(request, db))


@app.post("/profile")
def profile_update(
    request: Request,
    db: Session = Depends(get_db),
    full_name: str = Form(...),
    current_password: str = Form(""),
    new_password: str = Form(""),
    csrf: str = Form(...),
):
    user = require_user(request, db)
    verify_csrf(request, csrf)
    full_name = full_name.strip()
    if len(full_name) < 2:
        return _render_profile(request, user, error="Имя слишком короткое.")
    if new_password:
        if len(new_password) < 12:
            return _render_profile(request, user, error="Новый пароль — не короче 12 символов.")
        if not verify_password(current_password, user.password_hash):
            return _render_profile(request, user, error="Текущий пароль указан неверно.")
    user.full_name = full_name
    if new_password:
        user.password_hash = hash_password(new_password)
    db.commit()
    return _render_profile(request, user, success="Данные профиля обновлены.")


# ---------------------------------------------------------------------------
# Purchase / BlockCypher payments
# ---------------------------------------------------------------------------

@app.get("/purchase", response_class=HTMLResponse)
def purchase_page(request: Request, db: Session = Depends(get_db)):
    user = require_user(request, db)
    versions = db.scalars(
        select(SoftwareVersion).where(SoftwareVersion.is_available.is_(True))
    ).all()
    return templates.TemplateResponse(
        request=request,
        name="purchase.html",
        context={
            "request": request,
            "user": user,
            "csrf": csrf_token(request),
            "versions": versions,
            "error": None,
            "btc_configured": bool(BTC_ADDRESS and BLOCKCYPHER_TOKEN),
        },
    )


@app.post("/purchase")
def purchase(
    request: Request,
    db: Session = Depends(get_db),
    version_id: int = Form(...),
    machine_details: str = Form(""),
    csrf: str = Form(...),
):
    """
    Создание заказа + уникального input_address через BlockCypher Address Forwarding.
    Средства, поступившие на input_address, автоматически уходят на BTC_ADDRESS.
    """
    user = require_user(request, db)
    verify_csrf(request, csrf)
    version = db.get(SoftwareVersion, version_id)
    if not version or not version.is_available:
        raise HTTPException(404, "Версия недоступна")
    if not BTC_ADDRESS:
        raise HTTPException(503, "BTC_ADDRESS не задан в .env")
    if not BLOCKCYPHER_TOKEN:
        raise HTTPException(503, "BLOCKCYPHER_TOKEN не задан в .env")

    amount = Decimal(version.price)
    btc_amt = _btc_amount_for_eur(amount)

    # 1) Сначала фиксируем заказ в БД (чтобы был id для callback-логов)
    order = Order(
        user_id=user.id,
        version_id=version.id,
        amount=amount,
        status="pending_payment",
        machine_details=(machine_details or "").strip(),
        btc_amount=btc_amt,
        btc_address="",  # заполним после forward
        blockcypher_forward_id="",
    )
    db.add(order)
    db.commit()
    db.refresh(order)

    # 2) Создаём forwarding. При ошибке API — помечаем заказ и отдаём 502
    callback = f"{APP_BASE_URL}/api/payments/blockcypher-callback"
    try:
        fwd = blockcypher_create_forward(BTC_ADDRESS, callback)
    except HTTPException:
        # заказ остаётся без адреса; пользователь увидит ошибку и может создать новый
        order.payment_note = "BlockCypher forward failed"
        db.commit()
        raise

    order.btc_address = fwd["input_address"]
    order.blockcypher_forward_id = fwd["id"]
    db.commit()

    return RedirectResponse(f"/orders/{order.id}", status_code=303)


@app.get("/orders/{order_id}", response_class=HTMLResponse)
def order_detail(order_id: int, request: Request, db: Session = Depends(get_db)):
    user = require_user(request, db)
    order = db.scalar(select(Order).where(Order.id == order_id, Order.user_id == user.id))
    if not order:
        raise HTTPException(404)
    success = None
    if request.query_params.get("saved") == "1":
        success = "TXID сохранён. Нажмите «Проверить оплату» для сверки с BlockCypher."
    if request.query_params.get("paid") == "1":
        success = "Оплата подтверждена."
    return templates.TemplateResponse(
        request=request,
        name="order.html",
        context=_order_ctx(request, user, order, success=success),
    )


@app.post("/orders/{order_id}/txid")
def submit_txid(
    order_id: int,
    request: Request,
    db: Session = Depends(get_db),
    btc_txid: str = Form(...),
    payment_note: str = Form(""),
    csrf: str = Form(...),
):
    user = require_user(request, db)
    verify_csrf(request, csrf)
    order = db.scalar(select(Order).where(Order.id == order_id, Order.user_id == user.id))
    if not order:
        raise HTTPException(404)
    if order.status not in {"pending_payment", "payment_submitted"}:
        raise HTTPException(400, "Статус заказа не допускает изменение TXID.")
    txid = (btc_txid or "").strip().lower()
    if len(txid) < 8 or len(txid) > 120:
        return templates.TemplateResponse(
            request=request,
            name="order.html",
            context=_order_ctx(
                request, user, order, error="Укажите корректный TXID Bitcoin-транзакции."
            ),
        )
    order.btc_txid = txid
    order.payment_note = (payment_note or "").strip()
    if order.status == "pending_payment":
        order.status = "payment_submitted"
    db.commit()
    return RedirectResponse(f"/orders/{order.id}?saved=1", status_code=303)


@app.post("/orders/{order_id}/check-payment")
def check_payment(
    order_id: int,
    request: Request,
    db: Session = Depends(get_db),
    csrf: str = Form(...),
):
    """
    Опрос BlockCypher по input_address заказа.
    Идемпотентно и без гонок: статус меняется только через UPDATE ... WHERE status IN (...).
    """
    user = require_user(request, db)
    verify_csrf(request, csrf)
    order = db.scalar(select(Order).where(Order.id == order_id, Order.user_id == user.id))
    if not order:
        raise HTTPException(404)

    if order.status in {"paid", "fulfilled"}:
        return RedirectResponse(f"/orders/{order.id}?paid=1", status_code=303)

    msg, level = _evaluate_incoming_payment(order, db)
    db.refresh(order)
    if level == "success" and order.status == "paid":
        return RedirectResponse(f"/orders/{order.id}?paid=1", status_code=303)
    return templates.TemplateResponse(
        request=request,
        name="order.html",
        context=_order_ctx(
            request,
            user,
            order,
            error=msg if level == "error" else None,
            success=msg if level == "success" else None,
        ),
    )


@app.post("/api/payments/blockcypher-callback")
async def blockcypher_callback(request: Request, db: Session = Depends(get_db)):
    """
    Callback Address Forwarding / webhook.
    Типичное тело (forwarding):
      {
        "value": 100000000,
        "input_address": "1...",
        "destination": "bc1...",
        "transaction_hash": "abc...",
        "confirmations": 0
      }
    Требует публичный HTTPS (APP_BASE_URL=https://...).
    Локально 127.0.0.1 callback не придёт — используйте «Проверить оплату».
    """
    try:
        payload = await request.json()
    except Exception:
        return JSONResponse({"error": "invalid json"}, status_code=400)

    if not isinstance(payload, dict):
        return JSONResponse({"error": "invalid body"}, status_code=400)

    input_address = (
        (payload.get("input_address") or payload.get("address") or "").strip()
    )
    txid = (payload.get("transaction_hash") or payload.get("hash") or "").strip()
    try:
        confirmations = int(payload.get("confirmations") or 0)
    except (TypeError, ValueError):
        confirmations = 0
    try:
        value_sats = int(payload.get("value") or 0)
    except (TypeError, ValueError):
        value_sats = 0

    if not input_address:
        # Иногда приходит полный TX object — ищем наш адрес в outputs
        for out in payload.get("outputs") or []:
            addrs = out.get("addresses") or []
            if addrs:
                # не знаем какой наш — обработаем ниже поиском по всем pending
                pass
        logger.info("BlockCypher callback without input_address: keys=%s", list(payload.keys()))
        return JSONResponse({"ok": True, "note": "no input_address"})

    # Ищем заказ по input_address (уникален на заказ)
    order = db.scalar(
        select(Order).where(
            Order.btc_address == input_address,
            Order.status.in_(["pending_payment", "payment_submitted"]),
        )
    )
    if not order:
        logger.info("Callback: no pending order for %s", input_address)
        return JSONResponse({"ok": True, "note": "order not found or already paid"})

    # Проверка суммы, если известна ожидаемая
    if order.btc_amount and value_sats > 0:
        expected = _btc_to_satoshi(order.btc_amount)
        if value_sats + BTC_AMOUNT_TOLERANCE_SAT < expected:
            # частичная оплата — фиксируем tx, ждём
            if txid and not order.btc_txid:
                order.btc_txid = txid
                db.commit()
            return JSONResponse({"ok": True, "note": "partial amount"})

    if confirmations >= BTC_MIN_CONFIRMATIONS or value_sats > 0:
        if confirmations >= BTC_MIN_CONFIRMATIONS:
            _mark_order_paid_safe(db, order.id, txid=txid)
        else:
            _mark_payment_submitted_safe(db, order.id, txid=txid)

    return JSONResponse({"ok": True})


# ---------------------------------------------------------------------------
# Support
# ---------------------------------------------------------------------------

@app.get("/support", response_class=HTMLResponse)
def support_page(request: Request, db: Session = Depends(get_db)):
    user = require_user(request, db)
    tickets = db.scalars(
        select(SupportTicket)
        .where(SupportTicket.user_id == user.id)
        .order_by(SupportTicket.created_at.desc())
    ).all()
    return templates.TemplateResponse(
        request=request,
        name="support.html",
        context={
            "request": request,
            "user": user,
            "csrf": csrf_token(request),
            "tickets": tickets,
        },
    )


@app.post("/support")
def support_create(
    request: Request,
    db: Session = Depends(get_db),
    subject: str = Form(...),
    message: str = Form(...),
    csrf: str = Form(...),
):
    user = require_user(request, db)
    verify_csrf(request, csrf)
    if len(subject.strip()) < 4 or len(message.strip()) < 10:
        raise HTTPException(400, "Заполните тему и описание.")
    db.add(SupportTicket(user_id=user.id, subject=subject.strip(), message=message.strip()))
    db.commit()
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
    return templates.TemplateResponse(
        request=request,
        name="staff.html",
        context={
            "request": request,
            "user": user,
            "csrf": csrf_token(request),
            "tickets": tickets,
            "orders": orders,
        },
    )


@app.post("/staff/ticket/{ticket_id}")
def staff_ticket(
    ticket_id: int,
    request: Request,
    db: Session = Depends(get_db),
    status: str = Form(...),
    response_text: str = Form(""),
    csrf: str = Form(...),
):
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
def mark_order_paid(
    order_id: int,
    request: Request,
    db: Session = Depends(get_db),
    csrf: str = Form(...),
):
    user = require_user(request, db)
    if user.role != "admin":
        raise HTTPException(403)
    verify_csrf(request, csrf)
    # Race-safe: только из ожидающих оплату
    changed = _mark_order_paid_safe(db, order_id)
    if not changed:
        order = db.get(Order, order_id)
        if not order:
            raise HTTPException(404)
        raise HTTPException(400, f"Заказ в статусе «{order.status}», смена на paid невозможна.")
    return RedirectResponse("/staff", status_code=303)


@app.post("/staff/order/{order_id}/issue")
def issue_license(
    order_id: int,
    request: Request,
    db: Session = Depends(get_db),
    csrf: str = Form(...),
):
    """
    Выдача лицензии. Защита от гонки:
    - статус должен быть paid
    - license.order_id UNIQUE — повторный insert не создаст дубликат
    - UPDATE status → fulfilled только из paid
    """
    user = require_user(request, db)
    if user.role != "admin":
        raise HTTPException(403)
    verify_csrf(request, csrf)

    # Блокируем строку заказа на время операции (если СУБД поддерживает)
    order = db.scalar(select(Order).where(Order.id == order_id).with_for_update())
    if not order:
        raise HTTPException(404)
    if order.status != "paid":
        raise HTTPException(400, "Сначала подтвердите оплату (status=paid).")

    existing = db.scalar(select(License).where(License.order_id == order.id))
    if not existing:
        db.add(
            License(
                user_id=order.user_id,
                order_id=order.id,
                version_id=order.version_id,
                license_code="WC-" + secrets.token_urlsafe(24),
            )
        )

    result = db.execute(
        update(Order)
        .where(Order.id == order.id, Order.status == "paid")
        .values(status="fulfilled")
    )
    db.commit()
    if (result.rowcount or 0) == 0:
        # параллельно уже выдали
        pass
    return RedirectResponse("/staff", status_code=303)


@app.get("/health")
def health():
    return {
        "status": "ok",
        "btc_destination": bool(BTC_ADDRESS),
        "blockcypher_token": bool(BLOCKCYPHER_TOKEN),
        "network": f"{BLOCKCYPHER_COIN}/{BLOCKCYPHER_CHAIN}",
    }


if __name__ == "__main__":
    import uvicorn

    uvicorn.run(
        app,
        host=os.getenv("HOST", "127.0.0.1"),
        port=int(os.getenv("PORT", "8080")),
        log_level="info",
    )
