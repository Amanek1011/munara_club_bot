"""HTTP-сервер мини-приложения: статика + REST API.

Каждый запрос к /api/ должен содержать заголовок
    Authorization: tma <Telegram.WebApp.initData>
Подпись initData проверяется токеном бота. Дальше по Telegram ID ищется зал пользователя:
все запросы к данным выполняются только в его зале (gym_id), чужие данные недоступны.

Роли:
  * разработчик (ADMIN_ID)  — кабинет разработчика: все залы, подтверждения, оповещения, журнал.
                              Может открыть любой зал и работать в нём как владелец. В списках
                              сотрудников залов его не видно;
  * владелец (owner)        — всё в своём зале: доход, настройки, группы, тренеры и администраторы,
                              журнал, Excel. Других владельцев не видит. Новый сотрудник, которого
                              он добавил или пригласил, получает доступ после подтверждения разработчиком;
  * администратор (admin)   — только отмечает оплаты и замораживает абонементы;
  * тренер (trainer)        — спортсмены своих групп: добавляет, изменяет, удаляет, отмечает оплаты
                              и заморозки, напоминания своих групп, журнал и Excel своих групп.
                              Новую группу или удаление своей — только с подтверждения владельца
                              (если владельца нет — разработчика).
Чужое (другой зал или не своя группа у тренера) выглядит как «не найдено» (404).
"""
import asyncio
import logging
import time
from collections import deque
from html import escape
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path

from aiogram.utils.web_app import safe_parse_webapp_init_data
from aiohttp import web

import service
from config import config
from db import Database, GymSettings
from i18n import L, lang_from_telegram, tr

log = logging.getLogger(__name__)

WEBAPP_DIR = Path(__file__).parent / "webapp"
# Вход в мини-приложение действует час: данные входа подписаны Telegram для одного конкретного
# человека, а через час их уже нельзя использовать — нужно открыть приложение заново
INIT_DATA_MAX_AGE = timedelta(hours=1)

DB_KEY = web.AppKey("db", Database)
# Необязательный обработчик «создан новый зал» (бот уведомляет владельцев бота)
GYM_CREATED_KEY = web.AppKey("on_gym_created", object)
# Имя бота без @ — для ссылок-приглашений t.me/<бот>?start=inv_…
BOT_USERNAME_KEY = web.AppKey("bot_username", str)
# Отправка файла пользователю в чат с ботом: async (user_id, data: bytes, filename, caption)
SEND_FILE_KEY = web.AppKey("send_file", object)
# Ссылка на счёт в Telegram Stars за подписку зала: async (gym_id, user_id) -> str
INVOICE_KEY = web.AppKey("create_invoice", object)
# Сообщение пользователям в Telegram: async (user_ids, text, **подстановки) — текст переводится
# на язык каждого получателя, ошибки доставки игнорируются
NOTIFY_KEY = web.AppKey("notify", object)
# Оповещение всем (кабинет разработчика): async (user_ids, text, reply_to) — в фоне
BROADCAST_KEY = web.AppKey("broadcast", object)
# Резервная копия базы в чат: async (user_id)
BACKUP_KEY = web.AppKey("backup", object)


class ApiError(Exception):
    def __init__(self, status: int, message: str, **extra):
        super().__init__(message)
        self.status = status
        self.message = message
        self.extra = extra


class RateLimiter:
    """Не больше limit запросов за window секунд с одного ключа (Telegram ID).
    Защищает базу и бота от зациклившегося приложения или чужого скрипта с украденным входом."""

    def __init__(self, limit: int, window: float = 60.0):
        self.limit, self.window = limit, window
        self.hits: dict[int, deque] = {}

    def allow(self, key: int, now: float | None = None) -> bool:
        now = time.monotonic() if now is None else now
        if len(self.hits) > 5000:  # не копим память на тех, кто давно не заходил
            self.hits = {k: q for k, q in self.hits.items() if q and q[-1] > now - self.window}
        q = self.hits.setdefault(key, deque())
        while q and q[0] <= now - self.window:
            q.popleft()
        if len(q) >= self.limit:
            return False
        q.append(now)
        return True


# Обычная работа — это несколько запросов в минуту; лимиты с большим запасом
READ_LIMIT_KEY = web.AppKey("read_limit", RateLimiter)
WRITE_LIMIT_KEY = web.AppKey("write_limit", RateLimiter)
READ_LIMIT_PER_MIN = 180
WRITE_LIMIT_PER_MIN = 60

# Заголовки безопасности для страниц мини-приложения: скрипты — только свои и telegram.org,
# запросы — только к своему серверу
SECURITY_HEADERS = {
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
    "Content-Security-Policy": (
        "default-src 'self'; script-src 'self' https://telegram.org; style-src 'self' 'unsafe-inline'; "
        "img-src 'self' data:; connect-src 'self'; object-src 'none'; base-uri 'none'; form-action 'none'"
    ),
}


def _json_error(status: int, message: str, **extra) -> web.Response:
    return web.json_response({"error": message, **extra}, status=status)


@web.middleware
async def errors_middleware(request: web.Request, handler):
    try:
        response = await handler(request)
    except ApiError as e:
        return _json_error(e.status, tr(request.get("lang"), e.message), **e.extra)
    except service.NeedsConfirm as e:
        return _json_error(409, tr(request.get("lang"), e.template, **e.kw), confirm=True)
    except service.ValidationError as e:
        return _json_error(400, tr(request.get("lang"), e.template, **e.kw))
    except web.HTTPException as e:
        if request.path.startswith("/api/") and e.status >= 400:
            # Неизвестный адрес или метод API — тоже JSON, чтобы приложение показало понятную ошибку
            return _json_error(e.status, tr(request.get("lang"), "Функция недоступна — обновите приложение"))
        raise
    except Exception:
        log.exception("Ошибка при обработке %s %s", request.method, request.path)
        return _json_error(500, tr(request.get("lang"), "Внутренняя ошибка сервера"))
    if not request.path.startswith("/api/"):
        # Telegram агрессивно кэширует мини-приложения — пусть всегда перепроверяет
        response.headers["Cache-Control"] = "no-cache"
        response.headers.update(SECURITY_HEADERS)
    else:
        response.headers["Cache-Control"] = "no-store"  # личные данные не кладём в кэш
        response.headers["X-Content-Type-Options"] = "nosniff"
    return response


@web.middleware
async def auth_middleware(request: web.Request, handler):
    if not request.path.startswith("/api/"):
        return await handler(request)

    header = request.headers.get("Authorization", "")
    if not header.startswith("tma "):
        raise ApiError(401, "Откройте приложение из Telegram")
    try:
        data = safe_parse_webapp_init_data(config.token, header[4:])
    except ValueError:
        raise ApiError(401, "Неверная подпись Telegram")

    auth_date = data.auth_date
    if auth_date.tzinfo is None:
        auth_date = auth_date.replace(tzinfo=timezone.utc)
    if datetime.now(timezone.utc) - auth_date > INIT_DATA_MAX_AGE:
        raise ApiError(401, "Прошёл час с открытия приложения. Закройте его и откройте заново.", expired=True)

    if data.user is None:
        raise ApiError(403, "Нет доступа")
    limiter = request.app[READ_LIMIT_KEY if request.method == "GET" else WRITE_LIMIT_KEY]
    if not limiter.allow(data.user.id):
        log.warning("Слишком много запросов от %s (%s %s)", data.user.id, request.method, request.path)
        raise ApiError(429, "Слишком много запросов — подождите минуту")

    db = request.app[DB_KEY]
    request["user"] = data.user
    developer = data.user.id in config.admin_ids
    request["developer"] = developer
    request["lang"] = await db.get_lang(data.user.id) or lang_from_telegram(data.user.language_code)
    # Зал и роль пользователя (None — он ещё не создал зал и ни в одном не работает)
    member = await db.get_membership(data.user.id, developer=developer)
    if member is not None and not member["staff_name"]:
        # Имя для списка сотрудников и журнала берём из Telegram, только если владелец не задал своё
        await db.set_staff_name(data.user.id, _display_name(data.user))
        member = await db.get_membership(data.user.id, developer=developer)
    member = dict(member) if member is not None else None
    if member is not None and member["blocked"] and not developer:
        # Зал отключён разработчиком: данные не показываем, только сообщение и контакты поддержки
        request["blocked_gym"] = member["name"]
        member = None
    request["member"] = member
    return await handler(request)


# ---------- права ----------
def _is_dev(request: web.Request) -> bool:
    return request["developer"]


def _t(request: web.Request, text: str, **kw) -> str:
    return tr(request.get("lang"), text, **kw)


def _gym_id(request: web.Request) -> int:
    """id зала текущего пользователя; без зала доступ к данным запрещён."""
    member = request["member"]
    if member is None:
        if request.get("blocked_gym"):
            raise ApiError(403, _t(request, "Зал «{name}» временно отключён. Обратитесь в техподдержку.",
                                   name=request["blocked_gym"]), blocked=True)
        raise ApiError(403, "Сначала создайте зал")
    return member["id"]


def _role(request: web.Request) -> str:
    return request["member"]["role"]


def _require_role(request: web.Request, *roles: str) -> int:
    gym_id = _gym_id(request)
    if _role(request) not in roles:
        raise ApiError(403, "Недостаточно прав")
    return gym_id


def _require_owner(request: web.Request) -> int:
    return _require_role(request, "owner")


def _require_editor(request: web.Request) -> int:
    """Добавлять, изменять и удалять спортсменов могут владелец и тренер (администратор — нет)."""
    return _require_role(request, "owner", "trainer")


def _require_dev(request: web.Request) -> None:
    if not _is_dev(request):
        raise ApiError(403, "Недостаточно прав")


def _trainer_groups(request: web.Request) -> set[int] | None:
    """Группы тренера; None — ограничений нет (владелец, администратор)."""
    member = request["member"]
    return set(member["group_ids"]) if member["role"] == "trainer" else None


def _visible(request: web.Request, group_id: int | None) -> bool:
    allowed = _trainer_groups(request)
    return allowed is None or group_id in allowed


async def _athlete(request: web.Request, athlete_id: int) -> dict:
    """Спортсмен зала, доступный текущему сотруднику, иначе 404."""
    row = await request.app[DB_KEY].get_athlete(_gym_id(request), athlete_id)
    if row is None or not _visible(request, row["group_id"]):
        raise ApiError(404, "Спортсмен не найден")
    return row


def _display_name(user) -> str:
    name = " ".join(filter(None, [user.first_name, user.last_name])) or str(user.id)
    if user.username:
        name += f" (@{user.username})"
    return name[:100]


def _who(request: web.Request) -> str:
    member = request["member"]
    if _is_dev(request):
        return "Разработчик"
    return (member and member["staff_name"]) or _display_name(request["user"])


async def _notify(request: web.Request, user_ids, text: str, **kw) -> None:
    notify = request.app.get(NOTIFY_KEY)
    user_ids = [u for u in user_ids if u != request["user"].id]
    if notify is not None and user_ids:
        await notify(user_ids, text, **kw)


async def _real_owners(request: web.Request, gym_id: int) -> list[int]:
    """Владельцы зала, кроме разработчика (он мог остаться владельцем со старой версии)."""
    return [u for u in await request.app[DB_KEY].owner_ids(gym_id) if u not in config.admin_ids]


async def _notify_approvers(request: web.Request, gym_id: int, text: str, **kw) -> None:
    """Заявку тренера подтверждает владелец; если владельца в зале нет — разработчик."""
    owners = await _real_owners(request, gym_id)
    if owners:
        await _notify(request, owners, text + " Подтвердите: Настройки → Группы.", **kw)
    else:
        await _notify(request, config.admin_ids, text + " В зале нет владельца — подтвердите в кабинете разработчика.",
                      **kw)


async def _audit(request: web.Request, action: str, group_id: int | None = None, gym_id: int | None = None) -> None:
    gym_id = gym_id if gym_id is not None else request["member"]["id"]
    await request.app[DB_KEY].add_audit(gym_id, request["user"].id, _who(request), action, group_id)


def _support() -> dict:
    return {"telegram": config.dev_telegram, "whatsapp": config.dev_whatsapp}


# ---------- сериализация ----------
def _iso(d: date | None) -> str | None:
    return d.isoformat() if d else None


def _amount(a: Decimal | None) -> float | None:
    return float(a) if a is not None else None


def _money(a: Decimal | None, request) -> str:
    return f" · {a.normalize():f} {request['member']['currency']}" if a is not None else ""


def _freeze_json(f: service.Freeze | None, on: date) -> dict | None:
    if f is None:
        return None
    return {"id": f.id, "start": _iso(f.start), "end": _iso(f.end), "days": f.days(on),
            "active": f.is_active(on)}


def _athlete_json(row, on: date) -> dict:
    st = service.athlete_status(row, on)
    # С какого дня начнётся новый месяц при нажатии «Оплатил»
    next_start = service.renew_start(st.paid_until, on)
    return {
        "id": row["id"],
        "full_name": row["full_name"],
        "birth_date": _iso(row["birth_date"]),
        "group_id": row["group_id"],
        "group_name": row["group_name"],
        "last_payment": _iso(row["last_payment"]),
        "paid_until": _iso(st.paid_until),
        "days_left": st.days_left,
        "status": st.code,
        "freeze": _freeze_json(st.freeze, on),
        "next_period_start": _iso(next_start),
        # «Оплатил» продлит оплату до этой даты
        "renew_until": _iso(service.add_months(next_start, service.PAID_MONTHS)),
        "clients": row["clients"],
    }


def _gym_json(member) -> dict | None:
    if member is None:
        return None
    return {
        "id": member["id"],
        "name": member["name"],
        "role": member["role"],
        "group_ids": sorted(member["group_ids"]),
        "currency": member["currency"],
        "reminder_time": member["reminder_time"].strftime("%H:%M"),
        "reminder_days": sorted(member["reminder_days"]),
        "client_reminders": member["client_reminders"],
        "plan": _plan_json(member),
    }


def _plan_json(gym) -> dict:
    plan = service.gym_plan(gym, service.today())
    return {
        "kind": plan.kind, "until": _iso(plan.until), "limit": plan.limit, "athletes": plan.athletes,
        "can_add": plan.can_add, "price_stars": config.plan_price_stars, "days": config.plan_days,
        "free_athletes": config.free_athletes,
    }


def _group_json(row) -> dict:
    return {"id": row["id"], "name": row["name"], "athletes": row["athletes"],
            "reminder_time": row["reminder_time"].strftime("%H:%M"),
            "reminder_days": sorted(row["reminder_days"]),
            "client_reminders": bool(row["client_reminders"]),
            "delete_requested": row["delete_requested_by"] is not None}


def _group_reminders(body: dict):
    """Время и дни напоминаний группы из запроса; (None, None) — не передавали."""
    if "reminder_time" not in body and "reminder_days" not in body:
        return None, None
    return service.clean_time(body.get("reminder_time")), service.clean_weekdays(body.get("reminder_days"))


def _client_flag(body: dict) -> bool | None:
    return bool(body["client_reminders"]) if "client_reminders" in body else None


def _invite_link(request: web.Request, token: str) -> str:
    return f"https://t.me/{request.app[BOT_USERNAME_KEY]}?start=inv_{token}"


async def _json_body(request: web.Request) -> dict:
    try:
        body = await request.json()
    except ValueError:
        raise ApiError(400, "Некорректный JSON")
    if not isinstance(body, dict):
        raise ApiError(400, "Некорректный JSON")
    return body


def _int_param(request: web.Request, name: str) -> int:
    try:
        return int(request.match_info[name])
    except ValueError:
        raise ApiError(400, "Некорректный id")


async def _clean_group(request: web.Request, value) -> int | None:
    """Группа спортсмена: должна быть в этом зале, а у тренера — одной из его групп."""
    group_id = service.clean_group_id(value)
    allowed = _trainer_groups(request)
    if allowed is not None and group_id not in allowed:
        raise ApiError(400, "Тренер может записывать спортсменов только в свои группы")
    if group_id is not None and not await request.app[DB_KEY].group_exists(_gym_id(request), group_id):
        raise ApiError(400, "Группа не найдена — обновите приложение")
    return group_id


async def _clean_staff_groups(request: web.Request, gym_id: int, role: str, value) -> list[int]:
    if role != "trainer":
        return []
    # Тренера можно добавить и без групп: он сам попросит создать свою группу
    group_ids = service.clean_id_list(value)
    for gid in group_ids:
        if not await request.app[DB_KEY].group_exists(gym_id, gid):
            raise ApiError(400, "Группа не найдена — обновите приложение")
    return group_ids


# ---------- обработчики: зал ----------
async def index(request: web.Request) -> web.FileResponse:
    return web.FileResponse(WEBAPP_DIR / "index.html")


async def me(request: web.Request) -> web.Response:
    """Кто я и в каком зале. Мини-приложение вызывает это первым."""
    user = request["user"]
    db = request.app[DB_KEY]
    gyms = await db.list_memberships(user.id)
    pending = await db.pending_memberships(user.id)
    return web.json_response({
        "user": {"id": user.id, "first_name": user.first_name},
        "gym": _gym_json(request["member"]),
        "gyms": [{"id": g["id"], "name": g["name"], "role": g["role"]} for g in gyms],
        "pending_gyms": [{"id": g["id"], "name": g["name"], "role": g["role"]} for g in pending],
        "blocked_gym": request.get("blocked_gym"),
        "developer": _is_dev(request),
        "lang": request["lang"],
        "support": _support(),
        "can_create_gym": config.open_registration or _is_dev(request),
        "free_athletes": config.free_athletes,
    })


async def set_lang(request: web.Request) -> web.Response:
    """Язык приложения и сообщений бота: ru или ky."""
    body = await _json_body(request)
    if body.get("lang") not in ("ru", "ky"):
        raise ApiError(400, "Неизвестный язык")
    await request.app[DB_KEY].set_lang(request["user"].id, body["lang"])
    return web.json_response({"ok": True})


async def switch_gym(request: web.Request) -> web.Response:
    """Переключиться на другой зал, в котором пользователь работает."""
    body = await _json_body(request)
    try:
        gym_id = int(body.get("gym_id"))
    except (TypeError, ValueError):
        raise ApiError(400, "Не выбран зал")
    if not await request.app[DB_KEY].set_active_gym(request["user"].id, gym_id, developer=_is_dev(request)):
        raise ApiError(404, "Вы не работаете в этом зале")
    return web.json_response({"ok": True})


async def create_gym(request: web.Request) -> web.Response:
    """Регистрация нового зала: пользователь становится его владельцем (можно и второй зал)."""
    user = request["user"]
    if not (config.open_registration or _is_dev(request)):
        raise ApiError(403, "Регистрация новых залов закрыта — напишите в техподдержку")
    body = await _json_body(request)
    name = service.clean_gym_name(body.get("name"))
    if body.get("accept_terms") is not True:
        raise ApiError(400, "Подтвердите согласие спортсменов на обработку данных")
    settings = GymSettings(config.currency, config.reminder_time, tuple(sorted(config.reminder_days)))
    # Залы владельцев бота — без ограничений
    gym_id = await request.app[DB_KEY].create_gym(user.id, name, settings, _display_name(user),
                                                  free_forever=_is_dev(request))
    log.info("Пользователь %s создал зал %s «%s»", user.id, gym_id, name)
    on_gym_created = request.app.get(GYM_CREATED_KEY)
    if on_gym_created is not None:
        await on_gym_created(gym_id, name, user)
    return web.json_response({"id": gym_id}, status=201)


async def update_gym(request: web.Request) -> web.Response:
    gym_id = _require_owner(request)
    body = await _json_body(request)
    await request.app[DB_KEY].update_gym(
        gym_id,
        service.clean_gym_name(body.get("name")),
        # Валюта в приложении больше не меняется — оставляем ту, что есть
        service.clean_currency(body["currency"]) if body.get("currency") else request["member"]["currency"],
        service.clean_time(body.get("reminder_time")),
        service.clean_weekdays(body.get("reminder_days")),
        bool(body.get("client_reminders", True)),
    )
    await _audit(request, "Изменены настройки зала")
    return web.json_response({"ok": True})


async def delete_gym(request: web.Request) -> web.Response:
    """Удалить зал со всеми данными. Для подтверждения нужно ввести название зала."""
    gym_id = _require_owner(request)
    body = await _json_body(request)
    if " ".join(str(body.get("confirm") or "").split()).lower() != request["member"]["name"].lower():
        raise ApiError(400, "Название зала введено неверно")
    others = await request.app[DB_KEY].owner_ids(gym_id)
    await request.app[DB_KEY].delete_gym(gym_id)
    log.info("Пользователь %s удалил зал %s", request["user"].id, gym_id)
    await _notify(request, others, "{who} удалил зал «{gym}» со всеми данными.",
                  who=_who(request), gym=request["member"]["name"])
    return web.json_response({"ok": True})


async def plan_invoice(request: web.Request) -> web.Response:
    """Ссылка на оплату подписки звёздами Telegram (открывается через Telegram.WebApp.openInvoice)."""
    gym_id = _require_owner(request)
    create_invoice = request.app.get(INVOICE_KEY)
    if create_invoice is None or config.free_athletes <= 0:
        raise ApiError(503, "Оплата недоступна")
    return web.json_response({"link": await create_invoice(gym_id, request["user"].id)})


async def privacy(request: web.Request) -> web.Response:
    html = (WEBAPP_DIR / "privacy.html").read_text(encoding="utf-8")
    contacts = []
    if config.dev_telegram:
        contacts.append(f"Telegram @{config.dev_telegram}")
    if config.dev_whatsapp:
        contacts.append(f"WhatsApp +{config.dev_whatsapp}")
    if config.support_contact and config.support_contact.lstrip("@") != config.dev_telegram:
        contacts.insert(0, config.support_contact)
    contact = ", ".join(contacts) or "владельцу бота через Telegram"
    return web.Response(text=html.replace("{{CONTACT}}", escape(contact)), content_type="text/html")


# ---------- обработчики: спортсмены ----------
async def list_athletes(request: web.Request) -> web.Response:
    db = request.app[DB_KEY]
    gym_id = _gym_id(request)
    on = service.today()
    athletes = [_athlete_json(r, on) for r in await db.list_athletes(gym_id) if _visible(request, r["group_id"])]
    groups = [_group_json(g) for g in await db.list_groups(gym_id) if _visible(request, g["id"])]
    # Доход за месяц видит только владелец
    income = await db.month_income(gym_id, on.replace(day=1), on) if _role(request) == "owner" else None
    return web.json_response({
        "today": on.isoformat(),
        "currency": request["member"]["currency"],
        "month_income": _amount(income),
        "groups": groups,
        "athletes": athletes,
    })


async def get_athlete(request: web.Request) -> web.Response:
    db = request.app[DB_KEY]
    gym_id = _gym_id(request)
    athlete_id = _int_param(request, "id")
    row = await _athlete(request, athlete_id)
    on = service.today()
    data = _athlete_json(row, on)
    data["freezes"] = [_freeze_json(f, on) for f in row["freezes"]]
    data["last_amount"] = _amount(await db.last_amount(gym_id, athlete_id))
    data["payments"] = [
        {
            "id": p["id"],
            "paid_on": _iso(p["paid_on"]),
            "period_start": _iso(p["period_start"]),
            "period_end": _iso(service.add_months(p["period_start"], service.PAID_MONTHS)),
            "amount": _amount(p["amount"]),
            "kind": p["kind"],
        }
        for p in await db.list_payments(gym_id, athlete_id)
    ]
    data["subscribers"] = [{"user_id": c["user_id"], "name": c["name"] or f"ID {c['user_id']}"}
                           for c in await db.list_clients(gym_id, athlete_id)]
    return web.json_response(data)


async def _check_same_name(request: web.Request, gym_id: int, name: str, exclude_id: int | None, body: dict) -> None:
    """Спортсмен с таким ФИО уже есть — спрашиваем подтверждение (бывают тёзки), иначе 409."""
    if body.get("force") is True:
        return
    other = await request.app[DB_KEY].same_name(gym_id, name, exclude_id)
    if other is None:
        return
    where = ""
    if _visible(request, other["group_id"]):  # чужую группу тренеру не раскрываем
        if other["group_name"]:
            where = f" ({_t(request, 'группа')} «{other['group_name']}»"
            where += f", {service.fmt_date(other['birth_date'])})" if other["birth_date"] else ")"
        elif other["birth_date"]:
            where = f" ({service.fmt_date(other['birth_date'])})"
    raise ApiError(409, _t(request, "Спортсмен «{name}» уже есть{where}. Это другой человек с таким же ФИО?",
                           name=other["full_name"], where=where), duplicate=True)


async def create_athlete(request: web.Request) -> web.Response:
    db = request.app[DB_KEY]
    gym_id = _require_editor(request)
    if not service.gym_plan(request["member"], service.today()).can_add:
        raise ApiError(402, _t(request, "Бесплатно можно вести до {n} спортсменов. "
                                        "Владелец зала может оформить подписку: Настройки → Подписка",
                               n=config.free_athletes))
    body = await _json_body(request)
    name = service.clean_name(body.get("full_name"))
    birth = service.clean_birth_date(body.get("birth_date"))
    group_id = await _clean_group(request, body.get("group_id"))
    paid_on = service.clean_paid_on(body["paid_on"]) if body.get("paid_on") else None
    amount = service.clean_amount(body.get("amount")) if paid_on else None
    await _check_same_name(request, gym_id, name, None, body)

    athlete_id = await db.add_athlete(gym_id, name, birth, group_id, paid_on, amount)
    await _audit(request, f"Добавлен спортсмен {name}"
                 + (f", оплата с {service.fmt_date(paid_on)}{_money(amount, request)}" if paid_on else ""), group_id)
    return web.json_response({"id": athlete_id}, status=201)


async def update_athlete(request: web.Request) -> web.Response:
    db = request.app[DB_KEY]
    gym_id = _require_editor(request)
    athlete_id = _int_param(request, "id")
    old = await _athlete(request, athlete_id)
    body = await _json_body(request)
    name = service.clean_name(body.get("full_name"))
    birth = service.clean_birth_date(body.get("birth_date"))
    group_id = await _clean_group(request, body.get("group_id"))
    if name.lower() != old["full_name"].lower():
        await _check_same_name(request, gym_id, name, athlete_id, body)
    if not await db.update_athlete(gym_id, athlete_id, name, birth, group_id):
        raise ApiError(404, "Спортсмен не найден")
    await _audit(request, f"Изменены данные: {old['full_name']}"
                 + (f" → {name}" if name != old["full_name"] else ""), group_id)
    return web.json_response({"ok": True})


async def delete_athlete(request: web.Request) -> web.Response:
    """Удалить спортсмена: владелец — любого, тренер — только из своих групп
    (чужих _athlete и так не находит). Об удалении тренером сообщаем владельцам."""
    gym_id = _require_editor(request)
    athlete_id = _int_param(request, "id")
    row = await _athlete(request, athlete_id)
    if not await request.app[DB_KEY].delete_athlete(gym_id, athlete_id):
        raise ApiError(404, "Спортсмен не найден")
    await _audit(request, f"Удалён спортсмен {row['full_name']}", row["group_id"])
    member = request["member"]
    if member["role"] == "trainer":
        await _notify(request, await request.app[DB_KEY].owner_ids(gym_id),
                      "Тренер {who} удалил спортсмена {name} (группа «{group}») в зале «{gym}» вместе с историей оплат."
                      if row["group_name"] else
                      "Тренер {who} удалил спортсмена {name} в зале «{gym}» вместе с историей оплат.",
                      who=_who(request), name=row["full_name"], group=row["group_name"], gym=member["name"])
    return web.json_response({"ok": True})


# ---------- обработчики: оплаты (все роли) ----------
async def renew_athlete(request: web.Request) -> web.Response:
    """Кнопка «Оплатил»: +1 месяц к текущему сроку, дата цикла не сбивается
    (после долгого перерыва — с сегодняшнего дня)."""
    db = request.app[DB_KEY]
    gym_id = _gym_id(request)
    athlete_id = _int_param(request, "id")
    row = await _athlete(request, athlete_id)
    body = await _json_body(request) if request.can_read_body else {}
    if "amount" in body:
        amount = service.clean_amount(body["amount"])
    else:
        amount = await db.last_amount(gym_id, athlete_id)  # та же сумма, что в прошлый раз
    result = await db.renew(gym_id, athlete_id, service.today(), amount, force=body.get("force") is True)
    if result is None:
        raise ApiError(404, "Спортсмен не найден")
    payment_id, period_start = result
    paid_until = service.add_months(period_start, service.PAID_MONTHS)
    await _audit(request, f"Оплата: {row['full_name']}, до {service.fmt_date(paid_until)}{_money(amount, request)}",
                 row["group_id"])
    return web.json_response({
        "id": payment_id,
        "period_start": _iso(period_start),
        "paid_until": _iso(paid_until),
    }, status=201)


async def delete_payment(request: web.Request) -> web.Response:
    db = request.app[DB_KEY]
    gym_id = _gym_id(request)
    payment_id = _int_param(request, "id")
    owner = await db.payment_owner(gym_id, payment_id)
    if owner is None or not _visible(request, owner["group_id"]):
        raise ApiError(404, "Оплата не найдена")
    if await db.delete_payment(gym_id, payment_id) is None:
        raise ApiError(404, "Оплата не найдена")
    await _audit(request, f"Удалена оплата: {owner['full_name']}, месяц с {service.fmt_date(owner['period_start'])}",
                 owner["group_id"])
    return web.json_response({"ok": True})


# ---------- обработчики: заморозки (все роли) ----------
async def create_freeze(request: web.Request) -> web.Response:
    """Заморозить абонемент: {start, end} — end (день возвращения) можно не указывать."""
    db = request.app[DB_KEY]
    athlete_id = _int_param(request, "id")
    row = await _athlete(request, athlete_id)
    body = await _json_body(request)
    start = service.parse_date(body.get("start"), "дату начала заморозки")
    end = service.parse_date(body.get("end"), "дату возвращения", required=False)
    freeze_id = await db.add_freeze(_gym_id(request), athlete_id, start, end, service.today())
    if freeze_id is None:
        raise ApiError(404, "Спортсмен не найден")
    await _audit(request, f"Заморозка: {row['full_name']}, с {service.fmt_date(start)}"
                          + (f" по {service.fmt_date(end)}" if end else " без даты"), row["group_id"])
    return web.json_response({"id": freeze_id}, status=201)


async def _freeze_owner(request: web.Request, freeze_id: int):
    owner = await request.app[DB_KEY].freeze_owner(_gym_id(request), freeze_id)
    if owner is None or not _visible(request, owner["group_id"]):
        raise ApiError(404, "Заморозка не найдена")
    return owner


async def stop_freeze(request: web.Request) -> web.Response:
    """Разморозить сегодня."""
    freeze_id = _int_param(request, "id")
    owner = await _freeze_owner(request, freeze_id)
    if await request.app[DB_KEY].stop_freeze(_gym_id(request), freeze_id, service.today()) is None:
        raise ApiError(404, "Заморозка не найдена")
    await _audit(request, f"Разморожен: {owner['full_name']}", owner["group_id"])
    return web.json_response({"ok": True})


async def delete_freeze(request: web.Request) -> web.Response:
    freeze_id = _int_param(request, "id")
    owner = await _freeze_owner(request, freeze_id)
    if await request.app[DB_KEY].delete_freeze(_gym_id(request), freeze_id) is None:
        raise ApiError(404, "Заморозка не найдена")
    await _audit(request, f"Удалена заморозка: {owner['full_name']}, с {service.fmt_date(owner['start_date'])}",
                 owner["group_id"])
    return web.json_response({"ok": True})


# ---------- обработчики: группы ----------
async def list_groups(request: web.Request) -> web.Response:
    groups = await request.app[DB_KEY].list_groups(_gym_id(request))
    return web.json_response([_group_json(g) for g in groups if _visible(request, g["id"])])


async def create_group(request: web.Request) -> web.Response:
    """Владелец создаёт группу сразу; тренер — заявку, её подтверждает владелец (или разработчик,
    если владельца нет)."""
    db = request.app[DB_KEY]
    gym_id = _require_role(request, "owner", "trainer")
    trainer = _role(request) == "trainer"
    body = await _json_body(request)
    name = service.clean_group_name(body.get("name"))
    # Напоминания новой группы задаёт владелец; у заявки тренера — как у зала (потом можно поменять)
    r_time, r_days = (None, None) if trainer else _group_reminders(body)
    group_id = await db.add_group(gym_id, name, requested_by=request["user"].id if trainer else None,
                                  reminder_time=r_time, reminder_days=r_days)
    if group_id is None:
        raise ApiError(409, "Группа с таким названием уже есть")
    if trainer:
        await _audit(request, f"Заявка на группу {name}", group_id)
        await _notify_approvers(request, gym_id, "Тренер {who} просит создать группу «{name}» в зале «{gym}».",
                                who=_who(request), name=name, gym=request["member"]["name"])
        return web.json_response({"id": group_id, "pending": True}, status=201)
    if _client_flag(body) is not None:
        await db.set_group_reminders(gym_id, group_id, *(await _current_reminders(request, gym_id, group_id)),
                                     client_reminders=_client_flag(body))
    await _audit(request, f"Создана группа {name}", group_id)
    return web.json_response({"id": group_id, "pending": False}, status=201)


async def _current_reminders(request: web.Request, gym_id: int, group_id: int):
    for g in await request.app[DB_KEY].list_groups(gym_id):
        if g["id"] == group_id:
            return g["reminder_time"], list(g["reminder_days"])
    raise ApiError(404, "Группа не найдена")


async def pending_groups(request: web.Request) -> web.Response:
    """Заявки на группы: владельцу — все, тренеру — его собственные, администратору — никаких."""
    gym_id = _gym_id(request)
    role = _role(request)
    if role == "admin":
        return web.json_response([])
    mine = request["user"].id if role == "trainer" else None
    rows = await request.app[DB_KEY].list_pending_groups(gym_id, mine)
    return web.json_response([_pending_json(r) for r in rows])


def _pending_json(r) -> dict:
    return {"id": r["id"], "name": r["name"], "kind": r["kind"], "gym_id": r["gym_id"], "gym_name": r["gym_name"],
            "trainer": r["trainer_name"] or f"ID {r['requested_by']}"}


async def _approve_group_in(request: web.Request, gym_id: int, group_id: int, gym_name: str) -> None:
    row = await request.app[DB_KEY].approve_group(gym_id, group_id)
    if row is None:
        raise ApiError(404, "Заявка не найдена")
    if row == "exists":
        raise ApiError(409, "Группа с таким названием уже есть. Отклоните заявку или переименуйте существующую группу.")
    if row["kind"] == "create":
        await _audit(request, f"Подтверждена группа {row['name']}", group_id, gym_id)
        await _notify(request, [row["requested_by"]],
                      "Группа «{name}» подтверждена — можно добавлять спортсменов.", name=row["name"])
    else:
        await _audit(request, f"Удалена группа {row['name']} (по просьбе тренера)", group_id, gym_id)
        await _notify(request, [row["requested_by"]], "Группа «{name}» удалена, как вы просили.", name=row["name"])


async def _reject_group_in(request: web.Request, gym_id: int, group_id: int) -> None:
    row = await request.app[DB_KEY].reject_group(gym_id, group_id)
    if row is None:
        raise ApiError(404, "Заявка не найдена")
    withdrawn = row["requested_by"] == request["user"].id
    await _audit(request, ("Отозвана" if withdrawn else "Отклонена") + f" заявка на группу {row['name']}"
                 + (" (удаление)" if row["kind"] == "delete" else ""), group_id, gym_id)
    if not withdrawn:
        await _notify(request, [row["requested_by"]],
                      "Заявка на группу «{name}» отклонена." if row["kind"] == "create"
                      else "Просьба удалить группу «{name}» отклонена.", name=row["name"])


async def approve_group(request: web.Request) -> web.Response:
    gym_id = _require_owner(request)
    await _approve_group_in(request, gym_id, _int_param(request, "id"), request["member"]["name"])
    return web.json_response({"ok": True})


async def reject_group(request: web.Request) -> web.Response:
    """Отклонить заявку (владелец) или отозвать свою (тренер)."""
    gym_id = _gym_id(request)
    group_id = _int_param(request, "id")
    group = await request.app[DB_KEY].get_group(gym_id, group_id)
    if group is None:
        raise ApiError(404, "Заявка не найдена")
    mine = request["user"].id in (group["requested_by"], group["delete_requested_by"])
    if _role(request) != "owner" and not (_role(request) == "trainer" and mine):
        raise ApiError(403, "Недостаточно прав")
    await _reject_group_in(request, gym_id, group_id)
    return web.json_response({"ok": True})


async def rename_group(request: web.Request) -> web.Response:
    """Владелец переименовывает группу и (необязательно) меняет её напоминания."""
    gym_id = _require_owner(request)
    group_id = _int_param(request, "id")
    body = await _json_body(request)
    name = service.clean_group_name(body.get("name"))
    r_time, r_days = _group_reminders(body)
    db = request.app[DB_KEY]
    old = await db.get_group(gym_id, group_id)
    result = await db.rename_group(gym_id, group_id, name)
    if result is None:
        raise ApiError(409, "Группа с таким названием уже есть")
    if not result or old is None:
        raise ApiError(404, "Группа не найдена")
    if old["name"] != name:
        await _audit(request, f"Группа {old['name']} переименована в {name}", group_id)
    if r_time is not None or _client_flag(body) is not None:
        await _save_group_reminders(request, gym_id, group_id, name, body, r_time, r_days)
    return web.json_response({"ok": True})


async def _save_group_reminders(request, gym_id: int, group_id: int, name: str, body: dict, r_time, r_days) -> None:
    if r_time is None:
        r_time, r_days = await _current_reminders(request, gym_id, group_id)
    await request.app[DB_KEY].set_group_reminders(gym_id, group_id, r_time, r_days, _client_flag(body))
    text = (f"{service.weekdays_text(r_days)} в {r_time.strftime('%H:%M')}" if r_days else "выключены")
    if _client_flag(body) is not None:
        text += ", спортсменам и родителям — " + ("да" if _client_flag(body) else "нет")
    await _audit(request, f"Напоминания группы {name}: {text}", group_id)


async def group_reminders(request: web.Request) -> web.Response:
    """Напоминания группы: владелец — любой, тренер — своей."""
    gym_id = _require_role(request, "owner", "trainer")
    group_id = _int_param(request, "id")
    if not _visible(request, group_id):
        raise ApiError(404, "Группа не найдена")
    group = await request.app[DB_KEY].get_group(gym_id, group_id)
    if group is None or group["status"] != "active":
        raise ApiError(404, "Группа не найдена")
    body = await _json_body(request)
    r_time, r_days = _group_reminders(body)
    await _save_group_reminders(request, gym_id, group_id, group["name"], body, r_time, r_days)
    return web.json_response({"ok": True})


async def delete_group(request: web.Request) -> web.Response:
    """Владелец удаляет группу (или отклоняет заявку). Тренер: свою заявку — отзывает, свою группу —
    просит удалить (подтверждает владелец, а если его нет — разработчик)."""
    db = request.app[DB_KEY]
    gym_id = _gym_id(request)
    group_id = _int_param(request, "id")
    group = await db.get_group(gym_id, group_id)
    if group is None:
        raise ApiError(404, "Группа не найдена")
    role = _role(request)
    me_id = request["user"].id
    if group["status"] == "pending":
        if role == "owner" or (role == "trainer" and group["requested_by"] == me_id):
            await _reject_group_in(request, gym_id, group_id)
            return web.json_response({"ok": True})
        raise ApiError(403, "Недостаточно прав")
    if role == "owner":
        if not await db.delete_group(gym_id, group_id):
            raise ApiError(404, "Группа не найдена")
        await _audit(request, f"Удалена группа {group['name']}", group_id)
        return web.json_response({"ok": True})
    if role == "trainer" and _visible(request, group_id):
        if group["delete_requested_by"] is not None:
            raise ApiError(409, "Удаление этой группы уже ждёт подтверждения")
        await db.request_group_delete(gym_id, group_id, me_id)
        await _audit(request, f"Просьба удалить группу {group['name']}", group_id)
        await _notify_approvers(request, gym_id, "Тренер {who} просит удалить группу «{name}» в зале «{gym}».",
                                who=_who(request), name=group["name"], gym=request["member"]["name"])
        return web.json_response({"ok": True, "pending": True})
    raise ApiError(403, "Недостаточно прав")


# ---------- обработчики: напоминания спортсменам и родителям ----------
async def create_client_link(request: web.Request) -> web.Response:
    _require_editor(request)
    athlete_id = _int_param(request, "id")
    row = await _athlete(request, athlete_id)
    token = await request.app[DB_KEY].create_client_link(_gym_id(request), athlete_id)
    if token is None:
        raise ApiError(404, "Спортсмен не найден")
    return web.json_response({"link": f"https://t.me/{request.app[BOT_USERNAME_KEY]}?start=cl_{token}",
                              "name": row["full_name"]}, status=201)


async def remove_client(request: web.Request) -> web.Response:
    _require_editor(request)
    athlete_id = _int_param(request, "id")
    row = await _athlete(request, athlete_id)
    if not await request.app[DB_KEY].remove_client(_gym_id(request), athlete_id, _int_param(request, "user_id")):
        raise ApiError(404, "Подписчик не найден")
    await _audit(request, f"Отключены напоминания: {row['full_name']}", row["group_id"])
    return web.json_response({"ok": True})


# ---------- обработчики: выгрузка в Excel (владелец — весь зал, тренер — свои группы) ----------
async def export_excel(request: web.Request) -> web.Response:
    """Собирает Excel-файл и отправляет его в чат с ботом. Каждая группа — на своём листе.
    (Скачивание файлов внутри мини-приложения в Telegram работает не везде.)"""
    gym_id = _require_role(request, "owner", "trainer")
    send_file = request.app.get(SEND_FILE_KEY)
    if send_file is None:
        raise ApiError(503, "Выгрузка недоступна")
    import export  # openpyxl нужен только здесь
    db = request.app[DB_KEY]
    on = service.today()
    groups = [(g["id"], g["name"]) for g in await db.list_groups(gym_id) if _visible(request, g["id"])]
    data = export.build_workbook(
        gym_name=request["member"]["name"],
        currency=request["member"]["currency"],
        on=on,
        groups=groups,
        with_ungrouped=_trainer_groups(request) is None,
        athletes=[a for a in await db.list_athletes(gym_id) if _visible(request, a["group_id"])],
        payments=[p for p in await db.export_payments(gym_id) if _visible(request, p["group_id"])],
        lang=request["lang"],
    )
    filename = f"oplaty_{on.isoformat()}.xlsx"
    await send_file(request["user"].id, data, filename,
                    _t(request, "Выгрузка «{gym}» на {date}", gym=request["member"]["name"], date=service.fmt_date(on)))
    await _audit(request, "Выгрузка в Excel")
    return web.json_response({"ok": True})


# ---------- обработчики: сотрудники и приглашения (владелец) ----------
def _staff_visible(request: web.Request, s) -> bool:
    """Владелец видит тренеров, администраторов и себя. Других владельцев и разработчика — нет."""
    if _is_dev(request):
        return True
    if s["user_id"] in config.admin_ids:
        return False
    return s["role"] != "owner" or s["user_id"] == request["user"].id


def _staff_json(request: web.Request, s) -> dict:
    return {"user_id": s["user_id"], "name": s["name"] or f"ID {s['user_id']}", "role": s["role"],
            "group_ids": sorted(s["group_ids"]), "status": s["status"], "me": s["user_id"] == request["user"].id}


async def list_staff(request: web.Request) -> web.Response:
    db = request.app[DB_KEY]
    gym_id = _require_owner(request)
    staff = [_staff_json(request, s) for s in await db.list_staff(gym_id) if _staff_visible(request, s)]
    invites = [
        {"token": i["token"], "role": i["role"], "group_ids": sorted(i["group_ids"]),
         "expires_at": i["expires_at"].isoformat(), "link": _invite_link(request, i["token"])}
        for i in await db.list_invites(gym_id)
    ]
    return web.json_response({"staff": staff, "invites": invites, "needs_approval": not _is_dev(request)})


async def _staff_target(request: web.Request, gym_id: int, user_id: int):
    s = await request.app[DB_KEY].get_staff(gym_id, user_id)
    if s is None or not _staff_visible(request, s):
        raise ApiError(404, "Сотрудник не найден")
    return s


def _staff_roles(request: web.Request) -> tuple[str, ...]:
    # Владельца назначает только разработчик
    return ("owner", "admin", "trainer") if _is_dev(request) else ("admin", "trainer")


async def add_staff(request: web.Request) -> web.Response:
    """Владелец добавляет сотрудника по Telegram ID — доступ появится после подтверждения
    разработчиком (разработчик добавляет сразу)."""
    db = request.app[DB_KEY]
    gym_id = _require_owner(request)
    body = await _json_body(request)
    user_id = service.clean_telegram_id(body.get("user_id"))
    name = service.clean_staff_name(body.get("name"))
    role = service.clean_role(body.get("role"), allowed=_staff_roles(request))
    group_ids = await _clean_staff_groups(request, gym_id, role, body.get("group_ids"))
    pending = not _is_dev(request)
    if await db.add_staff(gym_id, user_id, role, group_ids, name, request["user"].id, pending=pending) == "member":
        raise ApiError(409, "Этот человек уже есть в вашем зале")
    gym = request["member"]["name"]
    await _audit(request, f"Добавлен сотрудник {name} (ID {user_id}): {service.ROLE_NAMES[role]}"
                 + (" — ждёт подтверждения разработчика" if pending else ""))
    if pending:
        await _notify(request, config.admin_ids,
                      "Владелец {who} зала «{gym}» добавил: {name} (ID {user_id}), {role}. "
                      "Подтвердите в кабинете разработчика.",
                      who=_who(request), gym=gym, name=name, user_id=user_id, role=L(service.ROLE_NAMES[role]))
        await _notify(request, [user_id], "Вас добавили в зал «{gym}» как {role}. Доступ откроется после "
                                          "подтверждения — бот сообщит.", gym=gym, role=L(service.ROLE_NAMES[role]))
    else:
        await _notify(request, [user_id], "Вас добавили в зал «{gym}» как {role}. "
                                          "Нажмите /start, чтобы открыть приложение.",
                      gym=gym, role=L(service.ROLE_NAMES[role]))
    return web.json_response({"ok": True, "pending": pending}, status=201)


async def update_staff(request: web.Request) -> web.Response:
    gym_id = _require_owner(request)
    user_id = _int_param(request, "user_id")
    target = await _staff_target(request, gym_id, user_id)
    body = await _json_body(request)
    is_me = user_id == request["user"].id
    # Себе владелец меняет только имя: роль владельца снимает разработчик
    role = target["role"] if is_me and not _is_dev(request) else service.clean_role(
        body.get("role"), allowed=_staff_roles(request))
    group_ids = await _clean_staff_groups(request, gym_id, role, body.get("group_ids"))
    new_name = service.clean_staff_name(body["name"]) if body.get("name") else None
    result = await request.app[DB_KEY].update_staff(gym_id, user_id, role, group_ids, new_name)
    if result == "not_found":
        raise ApiError(404, "Сотрудник не найден")
    if result == "last_owner":
        raise ApiError(409, "В зале должен остаться хотя бы один владелец")
    await _audit(request, f"{target['name'] or user_id}: роль «{service.ROLE_NAMES[role]}»")
    return web.json_response({"ok": True})


async def remove_staff(request: web.Request) -> web.Response:
    gym_id = _require_owner(request)
    user_id = _int_param(request, "user_id")
    target = await _staff_target(request, gym_id, user_id)
    result = await request.app[DB_KEY].remove_staff(gym_id, user_id)
    if result == "not_found":
        raise ApiError(404, "Сотрудник не найден")
    if result == "last_owner":
        raise ApiError(409, "В зале должен остаться хотя бы один владелец")
    await _audit(request, f"{target['name'] or user_id} удалён из зала")
    return web.json_response({"ok": True})


async def create_invite(request: web.Request) -> web.Response:
    gym_id = _require_owner(request)
    body = await _json_body(request)
    role = service.clean_role(body.get("role"), allowed=("admin", "trainer"))
    group_ids = await _clean_staff_groups(request, gym_id, role, body.get("group_ids"))
    token = await request.app[DB_KEY].create_invite(gym_id, role, group_ids, request["user"].id)
    await _audit(request, f"Создано приглашение: {service.ROLE_NAMES[role]}")
    return web.json_response({"token": token, "link": _invite_link(request, token),
                              "needs_approval": not _is_dev(request)}, status=201)


async def revoke_invite(request: web.Request) -> web.Response:
    gym_id = _require_owner(request)
    if not await request.app[DB_KEY].revoke_invite(gym_id, request.match_info["token"]):
        raise ApiError(404, "Приглашение не найдено или уже использовано")
    return web.json_response({"ok": True})


def _audit_json(r) -> dict:
    return {"id": r["id"], "actor": r["actor"] or f"ID {r['user_id']}", "action": r["action"],
            "at": r["created_at"].astimezone(config.tz).strftime("%d.%m.%Y %H:%M"),
            "gym": r["gym_name"] if "gym_name" in r.keys() else None}


async def list_audit(request: web.Request) -> web.Response:
    """Журнал: владельцу — весь зал, тренеру — действия по его группам и его собственные."""
    gym_id = _require_role(request, "owner", "trainer")
    groups = _trainer_groups(request)
    rows = await request.app[DB_KEY].list_audit(
        gym_id, group_ids=sorted(groups) if groups is not None else None,
        user_id=request["user"].id if groups is not None else None)
    return web.json_response([_audit_json(r) for r in rows])


# ---------- кабинет разработчика ----------
async def dev_overview(request: web.Request) -> web.Response:
    _require_dev(request)
    db = request.app[DB_KEY]
    st = await db.dev_stats()
    pending_staff = [
        {"gym_id": s["gym_id"], "gym_name": s["gym_name"], "user_id": s["user_id"], "name": s["name"] or f"ID {s['user_id']}",
         "role": s["role"], "groups": s["group_names"] or "", "added_by": s["added_by_name"] or (
             f"ID {s['added_by']}" if s["added_by"] else ""),
         "at": s["created_at"].astimezone(config.tz).strftime("%d.%m.%Y %H:%M")}
        for s in await db.list_pending_staff()
    ]
    return web.json_response({
        "stats": {"gyms": st["gyms"], "blocked": st["blocked"], "athletes": st["athletes"], "staff": st["staff"],
                  "clients": st["clients"], "payments": st["payments"], "income": _amount(st["income"])},
        "pending_staff": pending_staff,
        "pending_groups": [_pending_json(r) for r in await db.list_pending_groups(None)],
    })


async def dev_gyms(request: web.Request) -> web.Response:
    _require_dev(request)
    return web.json_response([
        {"id": g["id"], "name": g["name"], "owners": g["owners"] or "", "athletes": g["athletes_count"],
         "staff": g["staff_count"], "groups": g["groups_count"], "blocked": g["blocked"],
         "created": g["created_at"].astimezone(config.tz).strftime("%d.%m.%Y")}
        for g in await request.app[DB_KEY].dev_gyms()
    ])


async def _dev_gym(request: web.Request):
    _require_dev(request)
    gym = await request.app[DB_KEY].get_gym(_int_param(request, "gym_id"))
    if gym is None:
        raise ApiError(404, "Зал не найден")
    return gym


async def dev_gym(request: web.Request) -> web.Response:
    gym = await _dev_gym(request)
    db = request.app[DB_KEY]
    return web.json_response({
        "id": gym["id"], "name": gym["name"], "blocked": gym["blocked"], "athletes": gym["athletes_count"],
        "staff": [_staff_json(request, s) for s in await db.list_staff(gym["id"])],
        "groups": [_group_json(g) for g in await db.list_groups(gym["id"])],
        "audit": [_audit_json(r) for r in await db.list_audit(gym["id"], limit=30)],
    })


async def dev_create_gym(request: web.Request) -> web.Response:
    """Разработчик заводит зал для владельца по его Telegram ID."""
    _require_dev(request)
    body = await _json_body(request)
    name = service.clean_gym_name(body.get("name"))
    owner_id = service.clean_telegram_id(body.get("owner_id"))
    owner_name = service.clean_staff_name(body.get("owner_name"))
    settings = GymSettings(config.currency, config.reminder_time, tuple(sorted(config.reminder_days)))
    db = request.app[DB_KEY]
    gym_id = await db.create_gym(owner_id, name, settings, owner_name)
    await db.add_audit(gym_id, request["user"].id, "Разработчик", f"Зал создан для владельца {owner_name} (ID {owner_id})")
    await _notify(request, [owner_id], "Для вас создан зал «{gym}» — вы его владелец. Нажмите /start, "
                                       "чтобы открыть приложение.", gym=name)
    return web.json_response({"id": gym_id}, status=201)


async def dev_open_gym(request: web.Request) -> web.Response:
    """Открыть зал в приложении и работать в нём как владелец."""
    gym = await _dev_gym(request)
    await request.app[DB_KEY].set_active_gym(request["user"].id, gym["id"], developer=True)
    return web.json_response({"ok": True})


async def dev_block_gym(request: web.Request) -> web.Response:
    gym = await _dev_gym(request)
    body = await _json_body(request)
    blocked = bool(body.get("blocked"))
    db = request.app[DB_KEY]
    await db.set_gym_blocked(gym["id"], blocked)
    await db.add_audit(gym["id"], request["user"].id, "Разработчик", "Зал отключён" if blocked else "Зал снова включён")
    await _notify(request, await _real_owners(request, gym["id"]),
                  "Зал «{gym}» временно отключён. Вопросы — в техподдержку." if blocked
                  else "Зал «{gym}» снова работает.", gym=gym["name"])
    return web.json_response({"ok": True})


async def dev_delete_gym(request: web.Request) -> web.Response:
    gym = await _dev_gym(request)
    body = await _json_body(request)
    if " ".join(str(body.get("confirm") or "").split()).lower() != gym["name"].lower():
        raise ApiError(400, "Название зала введено неверно")
    db = request.app[DB_KEY]
    owners = await _real_owners(request, gym["id"])
    await db.delete_gym(gym["id"])
    log.info("Разработчик %s удалил зал %s", request["user"].id, gym["id"])
    await _notify(request, owners, "Зал «{gym}» удалён разработчиком.", gym=gym["name"])
    return web.json_response({"ok": True})


async def dev_add_staff(request: web.Request) -> web.Response:
    gym = await _dev_gym(request)
    body = await _json_body(request)
    user_id = service.clean_telegram_id(body.get("user_id"))
    name = service.clean_staff_name(body.get("name"))
    role = service.clean_role(body.get("role"))
    group_ids = await _clean_staff_groups(request, gym["id"], role, body.get("group_ids"))
    db = request.app[DB_KEY]
    if await db.add_staff(gym["id"], user_id, role, group_ids, name, request["user"].id) == "member":
        raise ApiError(409, "Этот человек уже есть в этом зале")
    await db.add_audit(gym["id"], request["user"].id, "Разработчик",
                       f"Добавлен сотрудник {name} (ID {user_id}): {service.ROLE_NAMES[role]}")
    await _notify(request, [user_id], "Вас добавили в зал «{gym}» как {role}. Нажмите /start, чтобы открыть приложение.",
                  gym=gym["name"], role=L(service.ROLE_NAMES[role]))
    return web.json_response({"ok": True}, status=201)


async def dev_update_staff(request: web.Request) -> web.Response:
    gym = await _dev_gym(request)
    user_id = _int_param(request, "user_id")
    body = await _json_body(request)
    role = service.clean_role(body.get("role"))
    group_ids = await _clean_staff_groups(request, gym["id"], role, body.get("group_ids"))
    new_name = service.clean_staff_name(body["name"]) if body.get("name") else None
    result = await request.app[DB_KEY].update_staff(gym["id"], user_id, role, group_ids, new_name)
    if result == "not_found":
        raise ApiError(404, "Сотрудник не найден")
    if result == "last_owner":
        raise ApiError(409, "В зале должен остаться хотя бы один владелец")
    await request.app[DB_KEY].add_audit(gym["id"], request["user"].id, "Разработчик",
                                        f"ID {user_id}: роль «{service.ROLE_NAMES[role]}»")
    return web.json_response({"ok": True})


async def dev_remove_staff(request: web.Request) -> web.Response:
    gym = await _dev_gym(request)
    user_id = _int_param(request, "user_id")
    result = await request.app[DB_KEY].remove_staff(gym["id"], user_id)
    if result == "not_found":
        raise ApiError(404, "Сотрудник не найден")
    if result == "last_owner":
        raise ApiError(409, "В зале должен остаться хотя бы один владелец")
    await request.app[DB_KEY].add_audit(gym["id"], request["user"].id, "Разработчик", f"ID {user_id} удалён из зала")
    return web.json_response({"ok": True})


async def dev_staff_decision(request: web.Request) -> web.Response:
    """Подтвердить или отклонить сотрудника, которого добавил владелец."""
    gym = await _dev_gym(request)
    user_id = _int_param(request, "user_id")
    approve = request.match_info["action"] == "approve"
    db = request.app[DB_KEY]
    row = await (db.approve_staff if approve else db.reject_staff)(gym["id"], user_id)
    if row is None:
        raise ApiError(404, "Заявка не найдена")
    name = row["name"] or f"ID {user_id}"
    role = L(service.ROLE_NAMES[row["role"]])
    await db.add_audit(gym["id"], request["user"].id, "Разработчик",
                       f"{'Подтверждён' if approve else 'Отклонён'} сотрудник {name}: {service.ROLE_NAMES[row['role']]}")
    if approve:
        await _notify(request, [user_id], "Доступ открыт: вы — {role} в зале «{gym}». Нажмите /start, чтобы открыть "
                                          "приложение.", role=role, gym=gym["name"])
        await _notify(request, [row["added_by"]] if row["added_by"] else [],
                      "{name} подтверждён в зале «{gym}» ({role}).", name=name, gym=gym["name"], role=role)
    else:
        await _notify(request, [row["added_by"]] if row["added_by"] else [],
                      "Разработчик не подтвердил: {name} ({role}) в зале «{gym}».", name=name, gym=gym["name"],
                      role=role)
    return web.json_response({"ok": True})


async def dev_group_decision(request: web.Request) -> web.Response:
    gym = await _dev_gym(request)
    group_id = _int_param(request, "id")
    if request.match_info["action"] == "approve":
        await _approve_group_in(request, gym["id"], group_id, gym["name"])
    else:
        await _reject_group_in(request, gym["id"], group_id)
    return web.json_response({"ok": True})


BROADCAST_ROLES = ("owner", "admin", "trainer")


async def dev_broadcast(request: web.Request) -> web.Response:
    """Оповещение всем: владельцам, администраторам, тренерам и (или) подписанным родителям."""
    _require_dev(request)
    body = await _json_body(request)
    text = " ".join(str(body.get("text") or "").split(" ")).strip()
    if not text:
        raise ApiError(400, "Введите текст оповещения")
    if len(text) > 3500:
        raise ApiError(400, "Текст слишком длинный — до 3500 символов")
    roles = [r for r in (body.get("roles") or []) if r in BROADCAST_ROLES]
    clients = bool(body.get("clients"))
    if not roles and not clients:
        raise ApiError(400, "Выберите, кому отправить")
    db = request.app[DB_KEY]
    recipients = [u for u in await db.broadcast_recipients(roles, clients) if u != request["user"].id]
    broadcast = request.app.get(BROADCAST_KEY)
    if broadcast is None:
        raise ApiError(503, "Оповещение недоступно")
    # Отправка идёт в фоне (Telegram разрешает около 30 сообщений в секунду), итог придёт в чат
    asyncio.get_running_loop().create_task(broadcast(recipients, text, request["user"].id))
    log.info("Разработчик %s отправляет оповещение %s получателям", request["user"].id, len(recipients))
    return web.json_response({"recipients": len(recipients)})


async def dev_audit(request: web.Request) -> web.Response:
    _require_dev(request)
    gym_id = request.query.get("gym_id")
    rows = await request.app[DB_KEY].list_all_audit(gym_id=int(gym_id) if gym_id and gym_id.isdigit() else None)
    return web.json_response([_audit_json(r) for r in rows])


async def dev_backup(request: web.Request) -> web.Response:
    _require_dev(request)
    backup = request.app.get(BACKUP_KEY)
    if backup is None:
        raise ApiError(503, "Резервная копия недоступна")
    await backup(request["user"].id)
    return web.json_response({"ok": True})


def create_app(db: Database, on_gym_created=None, bot_username: str = "bot", send_file=None,
               create_invoice=None, notify=None, broadcast=None, backup=None) -> web.Application:
    app = web.Application(middlewares=[errors_middleware, auth_middleware], client_max_size=64 * 1024)
    app[DB_KEY] = db
    app[GYM_CREATED_KEY] = on_gym_created
    app[BOT_USERNAME_KEY] = bot_username
    app[SEND_FILE_KEY] = send_file
    app[INVOICE_KEY] = create_invoice
    app[NOTIFY_KEY] = notify
    app[BROADCAST_KEY] = broadcast
    app[BACKUP_KEY] = backup
    app[READ_LIMIT_KEY] = RateLimiter(READ_LIMIT_PER_MIN)
    app[WRITE_LIMIT_KEY] = RateLimiter(WRITE_LIMIT_PER_MIN)
    app.router.add_get("/", index)
    app.router.add_get("/health", lambda _: web.Response(text="ok"))  # для проверок хостинга
    app.router.add_get("/privacy", privacy)
    app.router.add_static("/static/", WEBAPP_DIR)
    app.router.add_get("/api/me", me)
    app.router.add_put("/api/me/lang", set_lang)
    app.router.add_post("/api/gyms", create_gym)
    app.router.add_post("/api/me/gym", switch_gym)
    app.router.add_put("/api/gym", update_gym)
    app.router.add_delete("/api/gym", delete_gym)
    app.router.add_post("/api/plan/invoice", plan_invoice)
    app.router.add_get("/api/athletes", list_athletes)
    app.router.add_post("/api/athletes", create_athlete)
    app.router.add_get("/api/athletes/{id}", get_athlete)
    app.router.add_put("/api/athletes/{id}", update_athlete)
    app.router.add_delete("/api/athletes/{id}", delete_athlete)
    app.router.add_post("/api/athletes/{id}/renew", renew_athlete)
    app.router.add_post("/api/athletes/{id}/client-link", create_client_link)
    app.router.add_delete("/api/athletes/{id}/clients/{user_id}", remove_client)
    app.router.add_delete("/api/payments/{id}", delete_payment)
    app.router.add_post("/api/export", export_excel)
    app.router.add_post("/api/athletes/{id}/freezes", create_freeze)
    app.router.add_post("/api/freezes/{id}/stop", stop_freeze)
    app.router.add_delete("/api/freezes/{id}", delete_freeze)
    app.router.add_get("/api/groups", list_groups)
    app.router.add_post("/api/groups", create_group)
    app.router.add_get("/api/groups/pending", pending_groups)
    app.router.add_post("/api/groups/{id}/approve", approve_group)
    app.router.add_post("/api/groups/{id}/reject", reject_group)
    app.router.add_put("/api/groups/{id}/reminders", group_reminders)
    app.router.add_put("/api/groups/{id}", rename_group)
    app.router.add_delete("/api/groups/{id}", delete_group)
    app.router.add_get("/api/staff", list_staff)
    app.router.add_post("/api/staff", add_staff)
    app.router.add_put("/api/staff/{user_id}", update_staff)
    app.router.add_delete("/api/staff/{user_id}", remove_staff)
    app.router.add_post("/api/invites", create_invite)
    app.router.add_delete("/api/invites/{token}", revoke_invite)
    app.router.add_get("/api/audit", list_audit)
    # кабинет разработчика
    app.router.add_get("/api/dev/overview", dev_overview)
    app.router.add_get("/api/dev/gyms", dev_gyms)
    app.router.add_post("/api/dev/gyms", dev_create_gym)
    app.router.add_get("/api/dev/gyms/{gym_id}", dev_gym)
    app.router.add_delete("/api/dev/gyms/{gym_id}", dev_delete_gym)
    app.router.add_post("/api/dev/gyms/{gym_id}/open", dev_open_gym)
    app.router.add_post("/api/dev/gyms/{gym_id}/block", dev_block_gym)
    app.router.add_post("/api/dev/gyms/{gym_id}/staff", dev_add_staff)
    app.router.add_put("/api/dev/gyms/{gym_id}/staff/{user_id}", dev_update_staff)
    app.router.add_delete("/api/dev/gyms/{gym_id}/staff/{user_id}", dev_remove_staff)
    app.router.add_post("/api/dev/gyms/{gym_id}/staff/{user_id}/{action:approve|reject}", dev_staff_decision)
    app.router.add_post("/api/dev/gyms/{gym_id}/groups/{id}/{action:approve|reject}", dev_group_decision)
    app.router.add_post("/api/dev/broadcast", dev_broadcast)
    app.router.add_get("/api/dev/audit", dev_audit)
    app.router.add_post("/api/dev/backup", dev_backup)
    return app
