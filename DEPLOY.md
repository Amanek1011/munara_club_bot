# Запуск на хостинге

Telegram открывает мини-приложения только по постоянному **HTTPS**-адресу, поэтому
бот, мини-приложение и база работают на сервере, а не на домашнем компьютере.

> ⚠️ Бот с одним токеном может работать только в одном месте. Перед запуском на
> сервере остановите `main.py` на компьютере. Если потом запустить `main.py` на
> компьютере, он отключит webhook сервера — после этого сделайте на Render **Manual Deploy → Restart**.

---

## Render (бесплатно)

Особенности бесплатного Render и как проект с ними справляется:

| Ограничение Render Free | Решение в проекте |
|---|---|
| Сервис засыпает через 15 минут без запросов | Бот работает через **webhook**: каждое сообщение — входящий запрос, он будит сервис (первый ответ после сна — около минуты) |
| Во сне не работают напоминания | Отметка «сегодня отправлено» хранится в базе: если в 18:00 сервис спал, напоминание уйдёт при первом пробуждении в тот же день. Чтобы оно приходило вовремя, настройте пинг (шаг 5) |
| Бесплатная база Render **удаляется через 30 дней** | Используем внешний бесплатный PostgreSQL — **Neon** (без срока) |

### 1. База данных (Neon)
1. Зарегистрируйтесь на neon.tech и создайте проект (регион — Frankfurt, ближе к Render).
2. Скопируйте строку подключения (**Connection string**) — вида
   `postgresql://user:pass@ep-xxx.eu-central-1.aws.neon.tech/neondb?sslmode=require`.
   Таблицы бот создаст сам при первом запуске.

### 2. Код на GitHub
Загрузите проект в репозиторий на GitHub (можно приватный). Файл `.env` не попадёт туда —
он в `.gitignore`.

### 3. Создание сервиса
На dashboard.render.com: **New → Blueprint**, выберите репозиторий. Render прочитает
[render.yaml](render.yaml) и попросит заполнить:
- `TOKEN` — токен бота;
- `ADMIN_ID` — ваш Telegram ID;
- `DATABASE_URL` — строка из Neon.

Нажмите **Apply**. Сборка занимает 2–4 минуты.

Публичный адрес (`https://kungfu-bot-xxxx.onrender.com`) Render передаёт боту сам
(переменная `RENDER_EXTERNAL_URL`), вписывать его никуда не нужно.

### 4. Проверка
- В логах сервиса: `Режим webhook: https://….onrender.com/tg/webhook`.
- `https://….onrender.com/health` отвечает `ok`.
- Напишите боту `/start` → кнопка «Оплаты» откроет приложение.

### 5. Чтобы сервис не засыпал (рекомендуется)
На бесплатном cron-job.org создайте задачу: URL `https://….onrender.com/health`,
каждые 10 минут. Тогда приложение открывается сразу, а напоминания приходят ровно в 18:00.
Бесплатных 750 часов в месяц хватает на один сервис, работающий круглосуточно.

### Обновление
Сделайте `git push` — Render пересоберёт и перезапустит сервис сам.

### Перенос данных с компьютера
```powershell
pg_dump -U postgres -d munara_sportclub_bot -t athletes -t payments --data-only -f backup.sql
psql "СТРОКА_ИЗ_NEON" -f backup.sql
```
Перед этим запустите бота на Render хотя бы раз, чтобы он создал таблицы.

---

## Свой сервер (VPS)

Подойдёт любой VPS с Ubuntu 22.04/24.04 и 1 ГБ памяти (≈ 3–5 $ в месяц).
HTTPS-сертификат Caddy получает сам и бесплатно.

### 1. Домен
Нужен домен или поддомен. Создайте A-запись, указывающую на IP сервера, например
`pay.вашдомен.kg → 203.0.113.10`. Если домена нет, подойдёт бесплатный поддомен
(например, на duckdns.org).

### 2. Docker на сервере
```bash
curl -fsSL https://get.docker.com | sh
```

### 3. Код и настройки
```bash
git clone <адрес вашего репозитория> kung_fu_bot && cd kung_fu_bot
cp .env.example .env
nano .env
```
В `.env` заполните `TOKEN`, `ADMIN_ID`, `DB_USER`, `DB_PASSWORD`, `DB_NAME` и
`DOMAIN=pay.вашдомен.kg`. Поля `WEBAPP_URL`, `DB_HOST` и `DB_PORT` заполнять не нужно:
docker-compose задаёт их сам.

### 4. Запуск
```bash
docker compose up -d --build
docker compose logs -f bot
```
В логе должны появиться строки `Run polling for bot @…` и адрес `https://pay.вашдомен.kg`.
Напишите боту `/start` — кнопка «Оплаты» откроет приложение.

### Обновление после изменений в коде
```bash
git pull && docker compose up -d --build
```

### Перенос данных с компьютера (если они уже есть)
На компьютере:
```powershell
pg_dump -U postgres -d munara_sportclub_bot -t athletes -t payments --data-only -f backup.sql
```
Скопируйте `backup.sql` на сервер и выполните там:
```bash
docker compose exec -T db psql -U "$DB_USER" -d "$DB_NAME" < backup.sql
```

### Резервная копия базы на сервере
```bash
docker compose exec -T db pg_dump -U "$DB_USER" "$DB_NAME" > backup_$(date +%F).sql
```

---

## Railway

1. Загрузите проект в GitHub (файл `.env` туда не попадёт — он в `.gitignore`).
2. На railway.app: **New Project → Deploy from GitHub repo**. Dockerfile найдётся автоматически.
3. **+ New → Database → PostgreSQL**. В переменных сервиса бота добавьте
   `DATABASE_URL = ${{Postgres.DATABASE_URL}}`.
4. Добавьте переменные `TOKEN`, `ADMIN_ID`, `TIMEZONE`, `REMINDER_TIME`, `REMINDER_DAYS`, `CURRENCY`.
5. **Settings → Networking → Generate Domain** — получите адрес `https://….up.railway.app`.
   Впишите его в переменную `WEBAPP_URL` и перезапустите сервис (Redeploy).

Порт хостинг передаёт в переменной `PORT`, бот читает её сам.
Бесплатные тарифы, которые «засыпают» без трафика (например, Render Free), не подходят:
бот перестанет получать сообщения и не пришлёт напоминания.

---

## Проверка
- `https://<ваш адрес>/health` должен вернуть `ok`.
- Если открыть адрес в обычном браузере, появится «Откройте это приложение через кнопку
  в Telegram-боте» — так и должно быть: без подписи Telegram данные не выдаются.
