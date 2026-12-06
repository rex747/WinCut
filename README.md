# WinCut License Portal (исправленная версия)

Коммерческий портал лицензий WinCut: FastAPI + PostgreSQL + SQLAlchemy 2 + Jinja2.
Развёртывание без Docker и без Nginx (uvicorn + systemd). Оплата — Bitcoin на указанный кошелёк.

## Что исправлено относительно исходной версии

1. Пути к static/templates сделаны абсолютными относительно пакета (не зависят от CWD).
2. Поле `machine_details` теперь сохраняется в заказе.
3. Неавторизованный доступ к защищённым страницам — редирект на `/login?next=...` вместо «голого» 401.
4. Добавлен раздел **Профиль** (смена ФИО и пароля).
5. Добавлена **оплата Bitcoin**: адрес из `BTC_ADDRESS`, отображение на странице заказа, приём TXID от клиента, статус `payment_submitted`, подтверждение админом после проверки в блокчейне.
6. Демо-цены выставлены ненулевыми (требуют актуализации).
7. В админке видны TXID, адрес, примечания по оборудованию.

## Важно про лицензии и торговые марки

- Генерируемый `license_code` — **внутренний идентификатор**, не ключ активации производителя.
- Перед коммерческим запуском необходимо документально подтвердить право продажи лицензий WinCut и использования обозначений SCM / WinCut.
- Портал не позиционируется как официальный сайт SCM Group.

## Оплата Bitcoin — как это работает

1. В `.env` задаётся `BTC_ADDRESS` — ваш кошелёк.
2. Клиент создаёт заказ → видит адрес и (опционально) сумму в BTC.
3. Клиент переводит BTC, указывает в memo номер заказа, вводит TXID на сайте.
4. Администратор проверяет транзакцию в блокчейн-эксплорере (сумма, подтверждения, адрес) и нажимает «Подтвердить оплату».
5. Затем «Выдать лицензию».

Автоматическая проверка mempool/webhook **не** подключена (для этого нужны API вроде BlockCypher, mempool.space, BTCPay Server). Ручная проверка — осознанный безопасный минимум.

Опционально: `BTC_FIXED_RATE_EUR=95000` — фиксированный курс для отображения точной суммы BTC. Без него клиенту предлагается оплатить эквивалент в EUR по рыночному курсу.

## Установка (Ubuntu)

```bash
sudo apt update
sudo apt install python3 python3-venv python3-pip postgresql

sudo -u postgres psql <<'SQL'
CREATE USER wincut_user WITH PASSWORD 'strong-password';
CREATE DATABASE wincut_portal OWNER wincut_user;
SQL

cd /opt
sudo mkdir -p wincut-portal && sudo chown $USER:$USER wincut-portal
# скопируйте содержимое проекта в /opt/wincut-portal

cd /opt/wincut-portal
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env
# отредактируйте .env: APP_SECRET, DATABASE_URL, ADMIN_*, BTC_ADDRESS
```

Запуск для проверки:

```bash
set -a; source .env; set +a
uvicorn app.main:app --host 127.0.0.1 --port 8000
```

## systemd

`/etc/systemd/system/wincut-portal.service`:

```ini
[Unit]
Description=WinCut License Portal
After=network.target postgresql.service
Wants=postgresql.service

[Service]
Type=simple
User=wincut
Group=wincut
WorkingDirectory=/opt/wincut-portal
EnvironmentFile=/opt/wincut-portal/.env
ExecStart=/opt/wincut-portal/.venv/bin/uvicorn app.main:app --host 127.0.0.1 --port 8000 --workers 2
Restart=always
RestartSec=5
NoNewPrivileges=true
PrivateTmp=true
ProtectSystem=strict
ProtectHome=true
ReadWritePaths=/opt/wincut-portal

[Install]
WantedBy=multi-user.target
```

```bash
sudo systemctl daemon-reload
sudo systemctl enable --now wincut-portal
```

## Перед production

- HTTPS (Caddy, Traefik, cloud LB или certbot+прокси). Без HTTPS не ставьте `COOKIE_SECURE=true`.
- Резервное копирование PostgreSQL, миграции Alembic вместо `create_all`.
- Rate limiting, подтверждение email, политика ПДн.
- Реальные отзывы, видео, актуальные цены.
- Интеграция с механизмом выдачи настоящих ключей WinCut у правообладателя.
- По желанию: BTCPay Server / CoinGate / NOWPayments для автоматического подтверждения оплаты.

## Таблицы

`users`, `software_versions`, `orders` (включая BTC-поля), `licenses`, `support_tickets`.

## Запуск локально (без Docker, без uvicorn CLI, без Nginx)

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt

cp .env.example .env
# отредактируйте .env:
#   APP_SECRET — минимум 32 случайных символа
#   DATABASE_URL — строка подключения к PostgreSQL
#   ADMIN_EMAIL / ADMIN_PASSWORD
#   BTC_ADDRESS — ваш Bitcoin-кошелёк
#   PORT=8080 (по умолчанию)

python run.py
# → http://127.0.0.1:8080