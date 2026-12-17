"""Загрузка и проверка настроек из .env."""
import os
from dataclasses import dataclass
from datetime import time
from zoneinfo import ZoneInfo

from dotenv import load_dotenv

load_dotenv()


def _required(name: str) -> str:
    value = os.getenv(name, "").strip()
    if not value:
        raise RuntimeError(f"Переменная окружения {name} не задана (см. .env.example)")
    return value


def _parse_admin_ids(raw: str) -> frozenset[int]:
    try:
        return frozenset(int(x) for x in raw.replace(" ", "").split(",") if x)
    except ValueError:
        raise RuntimeError("ADMIN_ID должен быть числом или списком чисел через запятую")


def _parse_time(raw: str) -> time:
    try:
        hours, minutes = raw.split(":")
        return time(int(hours), int(minutes))
    except ValueError:
        raise RuntimeError("REMINDER_TIME должен быть в формате ЧЧ:ММ, например 18:00")


def _parse_days(raw: str) -> frozenset[int]:
    try:
        days = frozenset(int(x) for x in raw.replace(" ", "").split(",") if x)
    except ValueError:
        raise RuntimeError("REMINDER_DAYS — номера дней через запятую (0=пн … 6=вс)")
    if not days or not all(0 <= d <= 6 for d in days):
        raise RuntimeError("REMINDER_DAYS — номера дней через запятую (0=пн … 6=вс)")
    return days


@dataclass(frozen=True)
class Config:
    token: str
    # Владельцы бота (необязательно): получают уведомления о новых залах и команду /stats.
    # При переходе со «старой» версии с одним залом они становятся владельцами этого зала.
    admin_ids: frozenset[int]
    # 1 — любой пользователь Telegram может создать свой зал; 0 (по умолчанию) — только владельцы
    # бота (ADMIN_ID). Остальные попадают в бот только по приглашению или по ID, добавленному владельцем зала.
    open_registration: bool

    # Параметры подключения к PostgreSQL для asyncpg: либо {"dsn": DATABASE_URL}, либо user/password/…
    db_params: dict

    webapp_url: str | None
    # webhook — Telegram сам присылает сообщения на webapp_url (нужно для Render и других
    # хостингов, где сервис «засыпает»); иначе бот опрашивает Telegram (polling)
    use_webhook: bool
    web_host: str
    web_port: int
    # Раз в столько минут сервис сам заходит на свой публичный адрес (/health), чтобы бесплатный
    # Render не усыплял его через 15 минут без запросов. 0 — выключено. Работает только в режиме webhook.
    keep_alive_minutes: int
    # Во сколько (по TIMEZONE) бот присылает владельцам бота резервную копию базы; None — не присылать
    backup_time: time | None

    tz: ZoneInfo
    # Настройки по умолчанию для новых залов (каждый зал потом меняет их у себя)
    reminder_time: time
    reminder_days: frozenset[int]
    currency: str
    legacy_gym_name: str

    # Подписка залов: бесплатно до free_athletes спортсменов, дальше — plan_price_stars звёзд
    # Telegram за plan_days дней. free_athletes = 0 — без ограничений (подписка выключена).
    free_athletes: int
    plan_price_stars: int
    plan_days: int
    # Контакт для вопросов по оплате и данным (/paysupport, политика конфиденциальности), например @username
    support_contact: str
    # Техподдержка (разработчик): Telegram без @ и WhatsApp цифрами с кодом страны — показываются
    # в приложении, в /start и /help
    dev_telegram: str
    dev_whatsapp: str


def _digits(raw: str) -> str:
    """Номер WhatsApp для ссылки wa.me: только цифры, местный 0702… → 996702…"""
    digits = "".join(ch for ch in raw if ch.isdigit())
    if digits.startswith("0") and len(digits) == 10:
        digits = "996" + digits[1:]
    return digits


def _parse_backup_time(raw: str) -> time | None:
    raw = raw.strip().lower()
    if raw in ("", "0", "off", "no", "нет"):
        return None
    return _parse_time(raw)


def _db_params() -> dict:
    # Хостинги (Railway, Render, Neon…) обычно выдают одну строку DATABASE_URL
    url = os.getenv("DATABASE_URL", "").strip()
    if url:
        return {"dsn": url}
    return {
        "user": _required("DB_USER"),
        "password": _required("DB_PASSWORD"),
        "database": _required("DB_NAME"),
        "host": os.getenv("DB_HOST", "localhost"),
        "port": int(os.getenv("DB_PORT", "5432")),
    }


def load_config() -> Config:
    # На Render публичный адрес сервиса приходит в RENDER_EXTERNAL_URL — вписывать вручную не нужно
    webapp_url = (os.getenv("WEBAPP_URL", "").strip() or os.getenv("RENDER_EXTERNAL_URL", "").strip())
    webapp_url = webapp_url.rstrip("/") or None
    if webapp_url and not webapp_url.startswith("https://"):
        raise RuntimeError("WEBAPP_URL должен начинаться с https:// — Telegram не открывает http")

    use_webhook = os.getenv("USE_WEBHOOK", "0").strip().lower() in ("1", "true", "yes")
    if use_webhook and not webapp_url:
        raise RuntimeError("USE_WEBHOOK=1 требует публичный адрес: WEBAPP_URL или RENDER_EXTERNAL_URL")

    return Config(
        token=_required("TOKEN"),
        admin_ids=_parse_admin_ids(os.getenv("ADMIN_ID", "")),
        open_registration=os.getenv("OPEN_REGISTRATION", "0").strip().lower() in ("1", "true", "yes"),
        db_params=_db_params(),
        webapp_url=webapp_url,
        use_webhook=use_webhook,
        web_host=os.getenv("WEB_HOST", "127.0.0.1"),
        # PORT задают PaaS-хостинги (Railway, Render), WEB_PORT — для своего сервера
        web_port=int(os.getenv("PORT") or os.getenv("WEB_PORT", "8080")),
        tz=ZoneInfo(os.getenv("TIMEZONE", "Asia/Bishkek")),
        reminder_time=_parse_time(os.getenv("REMINDER_TIME", "18:00")),
        reminder_days=_parse_days(os.getenv("REMINDER_DAYS", "0,2,4")),
        currency=os.getenv("CURRENCY", "сом"),
        legacy_gym_name=os.getenv("GYM_NAME", "Мой зал"),
        free_athletes=int(os.getenv("FREE_ATHLETES", "0")),
        plan_price_stars=int(os.getenv("PLAN_PRICE_STARS", "350")),
        plan_days=int(os.getenv("PLAN_DAYS", "30")),
        support_contact=os.getenv("SUPPORT_CONTACT", "").strip(),
        dev_telegram=os.getenv("DEV_TELEGRAM", "Maniabek").strip().lstrip("@"),
        dev_whatsapp=_digits(os.getenv("DEV_WHATSAPP", "996702006028")),
        keep_alive_minutes=max(0, int(os.getenv("KEEP_ALIVE_MINUTES", "10"))),
        backup_time=_parse_backup_time(os.getenv("BACKUP_TIME", "03:00")),
    )


config = load_config()
