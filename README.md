# Одностраничный интернет‑магазин (Telegram WebApp + CryptoBot adapter)

Коротко: красивый анимированный SPA (1 товар) + бэкенд на FastAPI, который использует Telegram user‑account (Telethon) для создания счёта через @send (CryptoBot) и отправки ссылки покупателю.

⚠️ Важно по безопасности
- Никогда не комментируйте / не публикуйте `session` или `api_hash` в публичных репозиториях.
- Рекомендуется хранить данные в `.env` и не пушить его.

Что в проекте
- `frontend/index.html` — анимированная страница товара, адаптирована под Telegram WebApp
- `backend/main.py` — FastAPI + Telethon логика: отправляет команду в CryptoBot, ожидает ссылку и пересылает её покупателю. Сохраняет заказы в SQLite `orders.db` и предоставляет `/admin/orders`.
- `frontend/admin.html` — простая панель администратора для просмотра заказов
- `.env.example` — пример переменных окружения

Как запустить (Windows)
1) Скопируйте `.env.example` → `.env` и заполните `TELEGRAM_API_ID`, `TELEGRAM_API_HASH`.
2) Создайте виртуальное окружение и установите зависимости:
   python -m venv .venv
   .\.venv\Scripts\activate
   pip install -r backend\requirements.txt

3) Первый запуск Telethon: при старте он попросит номер телефона и код — это сохранит сессию (`merchant_session.session`).
   uvicorn backend.main:app --reload

4) Откройте в браузере: http://127.0.0.1:8000/ — страница магазина.

Как это работает (порядок)
1) Покупатель нажимает «Купить через Telegram» (в Telegram WebApp покупатель передаст свой user.id автоматически).
2) Бэкенд формирует команду для `@send` (шаблон в `INVOICE_TEMPLATE`) и отправляет её от вашего торгового аккаунта.
3) Скрипт ждёт ответ от CryptoBot — если в сообщении есть ссылка, она сохраняется и пересылается покупателю.
4) Подтверждение оплаты — слушатель сообщений от CryptoBot помечает ордер как `paid` по ключевым словам (может потребоваться адаптация под язык/формат бота).

Адаптация под ваш CryptoBot
- Для CryptoBot с `/invoices` поддержана автоматизация нажатий inline‑кнопок: настройте `INVOICE_TEMPLATE` и `INVOICE_BUTTON_SEQUENCE` в `.env` (по умолчанию: `Создать счёт|Одноразовый|Далее`).
- Сценарий: отправляем `/invoices`, автоматически кликаем последовательность кнопок (настраивается в `INVOICE_BUTTON_SEQUENCE`), отправляем сумму. Сайт показывает цену в `RUB` (100₽), а бэкенд автоматически конвертирует в `USD` по курсу `RUB_TO_USD_RATE` для передачи в CryptoBot. Ответ бота с текстом "Скопируйте ссылку, чтобы поделиться счётом:" парсится и пересылается покупателю.
- При необходимости подправлю распознавание текста оплаты (`paid` / `оплачен`) под реальные ответы бота.

Дальше (рекомендации и подготовка к продакшену)

Краткая дорожная карта — что сделать, чтобы это был настоящий интернет‑магазин:

1) Базы и миграции
- Заменить SQLite на PostgreSQL (или MySQL) для надёжности и бэкапов.
- Ввести ORM (SQLAlchemy) + Alembic для миграций.

2) Аутентификация и права
- Админ: безопасная авторизация (password + 2FA) или OAuth / SSO; сейчас в демо — простой ADMIN_KEY.
- Покупатель: Telegram Login Widget / WebApp + server‑side session/token.

3) Безопасность и приватность
- HTTPS (TLS) через reverse proxy (Cloudflare / Traefik / nginx) — отключить plain HTTP in prod.
- Хранить секреты в secret manager (not in .env in repo).
- Rate limiting, input validation, CSP, secure cookies, remove server info headers.
- Endpoint для экспорта/удаления данных (GDPR) — реализовано базовое удаление заказов.

4) Платежи, WebApp и уведомления
- Поддержать Telegram WebApp и Telegram Login (frontend уже обнаруживает WebApp).
- Для production рекомендуем использовать Bot API / Payments если хотите прямую интеграцию платежей.

5) Деплой и хостинг (бесплатные / low‑cost варианты)
- Oracle Cloud Always Free — полноценный VM + Autonomous DB (долговременный бесплатный вариант).
- Fly.io — лёгкие VM / контейнеры с бесплатной квотой (удобно для Telethon‑бота).
- Cloudflare Workers + Pages — фронтенд бесплатно; Workers для API (ограничения по длительным соединениям).
- Vercel — статический фронтенд; серверную часть можно вынести в Fly/Cloud Run.

6) CI / Backup / Monitoring
- Docker + docker‑compose / Kubernetes + health checks.
- Логи в централизованную систему, регулярные бэкапы БД, метрики + оповещения.

Готовность в репозитории (что я уже сделал)
- UI: единый шрифт/тема, главное меню, страница Privacy.
- Безопасность: добавлен простой ADMIN_KEY‑защищённый доступ к admin API (демо) и GDPR‑удаление заказов.
- Инфраструктура: подготовлю Docker/Docker‑compose по запросу.

Дальше могу сделать (по приоритету — подтвердите):
1. Перевести persistence на PostgreSQL + Alembic миграции.
2. Добавить полноценную аутентификацию (Telegram Login для покупателей, password/OAuth для админов).
3. Подготовить Dockerfile + docker‑compose с Postgres и systemd/unit файлы для VPS.
4. Настроить HTTPS / обратный прокси и инструкцию по развёртыванию на Fly.io / Oracle Free.

Скажите, какую из следующих задач выполнить следующей:
- A) Добавить PostgreSQL + миграции (рекомендуется для прод)
- B) Реализовать Telegram Login (WebApp + server auth)
- C) Добавить Dockerfile + docker‑compose и инструкцию деплоя (быстрая готовность)
- D) Сделать полноценную админ‑аутентификацию (пароль + сессии)

---

## Что я сделал за тебя (готово в репозитории)
- Dockerfile + .dockerignore + `docker-compose.yml` для локального теста
- `fly.toml` + GitHub Actions workflow (`.github/workflows/deploy-fly.yml`) для автоматического деплоя на Fly.io
- PowerShell helper `scripts/fly-setup.ps1` и `scripts/create_telethon_session.sh` для создания volume / сессии
- Secure-cookie переключатель (`COOKIE_SECURE`) и соответствующие правки в `backend/main.py`
- `.gitignore` и обновлённый `README.md` с подробной инструкцией

## Что осталось сделать тебе (нужно выполнить вручную)
1. Создать/задать секреты и токены — я не могу получить их за тебя:
   - TELEGRAM_API_ID, TELEGRAM_API_HASH, TELEGRAM_BOT_TOKEN
   - SECRET_KEY (сильная случайная строка), ADMIN_KEY, ADMIN_PASSWORD
   - (опционально) FLY_API_TOKEN для CI, FLY_APP_NAME если используешь GitHub Actions

2. На Fly.io (или в GitHub Actions) — выполнить команды (пример):
   - flyctl auth login
   - flyctl launch --name sunlight-shop --no-deploy
   - flyctl volumes create merchant_session --size 1 --region <region>
   - flyctl secrets set TELEGRAM_API_ID=... TELEGRAM_API_HASH=... TELEGRAM_BOT_TOKEN=... SECRET_KEY=... ADMIN_KEY=... ADMIN_PASSWORD=... COOKIE_SECURE=true
   - flyctl deploy

3. Создать Telethon session (в контейнере) — выполнить внутри instance:
   - flyctl ssh console -a sunlight-shop
   - sh scripts/create_telethon_session.sh
   Введёшь номер/код — сессия сохранится в volume `/data/merchant_session`.

4. Настроить WebApp кнопку в BotFather (URL → https://<your-app>.fly.dev) или отправить себе inline‑кнопку с web_app.url.

---

Если хочешь, могу сейчас:
- автоматически закоммитить и запушить все изменения (требуется доступ к твоему репозиторию),
- либо провести тебя по оставшимся шагам в терминале — укажи, что предпочитаешь.

Автозапуск на Windows (работает 24/7 с вашей машины, без платных провайдеров)

- Требование: компьютер должен оставаться включённым и подключённым к сети.
- Что делает: сервер (uvicorn) и localtunnel запускаются автоматически при входе в систему.

Шаги (выполните один раз в PowerShell, запущенном от имени пользователя):

1) Разрешите выполнение скриптов (в текущей сессии):
   Set-ExecutionPolicy -ExecutionPolicy RemoteSigned -Scope Process -Force

2) Зарегистрируйте автозапуск:
   .\scripts\setup-windows-autostart.ps1

3) Перезагрузите ПК или выйдите/войдите — сервисы запустятся автоматически.

Логи и отладка:
- Логи сервера и туннеля пишутся в папку `logs/`.
- Чтобы вручную перезапустить сервисы, запустите:
  powershell -File .\scripts\start_uvicorn.ps1
  powershell -File .\scripts\start_tunnel.ps1

Замечания:
- Этот способ держит сайт доступным, но зависит от вашей машины. Для полноценных 24/7-инстансов используйте VPS/Fly.io/Oracle (я помогу с деплоем).
Android (Termux) — бесплатно 24/7 (если телефон включён)

- Требование: устройство Android, установлен Termux и (рекомендуется) Termux:Boot.
- Что делает: запускает uvicorn + localtunnel и watchdog; можно настроить автозапуск при старте телефона.

Шаги (выполните в Termux):

1) Скопируйте проект в `$HOME/Sunlight` (git clone или scp).
2) Установите зависимости и localtunnel:
   bash ./scripts/termux-setup.sh
3) Поместите `merchant_session.session` в корень проекта (`$HOME/Sunlight/merchant_session.session`).
4) Запустите сервис сейчас:
   bash ./scripts/termux-start.sh
   — ИЛИ выполните всё одним шагом (рекомендуется):
     bash ./scripts/termux-quickstart.sh
5) Чтобы автозапускать на включении телефона (опционально), установите Termux:Boot и выполните:
   bash ./scripts/termux-boot-install.sh

Автор: примерный шаблон — настройте под свой CryptoBot и требования безопасности.
