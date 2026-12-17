"""HTTP-сервер мини-приложения: статика + REST API.

Каждый запрос к /api/ должен содержать заголовок
    Authorization: tma <Telegram.WebApp.initData>
Подпись initData проверяется токеном бота. Дальше по Telegram ID ищется зал пользователя:
все запросы к данным выполняются только в его зале (gym_id), чужие данные недоступны.

Права по ролям:
  * владелец (owner)        — всё: доход, настройки зала, сотрудники, приглашения, журнал;
  * администратор (admin)   — спортсмены, оплаты, заморозки, группы;
  * тренер (trainer)        — только спортсмены своих групп: оплаты и заморозки, добавление
                              в свои группы. Не удаляет спортсменов и не меняет группы.
Чужое (другой зал или не своя группа у тренера) выглядит как «не найдено» (404).
"""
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
# Сообщение пользователям в Telegram: async (user_ids, text) — ошибки доставки игнорируются
NOTIFY_KEY = web.AppKey("notify", object)

MANAGERS = ("owner", "admin")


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


class ApiError(Exception):
    def __init__(self, status: int, message: str, **extra):
        super().__init__(message)
        self.status = status
        self.message = message
        self.extra = extra


def _json_error(status: int, message: str, **extra) -> web.Response:
    return web.json_response({"error": message, **extra}, status=status)


@web.middleware
async def errors_middleware(request: web.Request, handler):
    try:
        response = await handler(request)
    except ApiError as e:
        return _json_error(e.status, e.message, **e.extra)
    except service.ValidationError as e:
        return _json_error(400, str(e))
    except service.NeedsConfirm as e:
        return _json_error(409, str(e), confirm=True)
    except web.HTTPException as e:
        if request.path.startswith("/api/") and e.status >= 400:
            # Неизвестный адрес или метод API — тоже JSON, чтобы приложение показало понятную ошибку
            return _json_error(e.status, "Функция недоступна — обновите приложение")
        raise
    except Exception:
        log.exception("Ошибка при обработке %s %s", request.method, request.path)
        return _json_error(500, "Внутренняя ошибка сервера")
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

    request["user"] = data.user
    # Зал и роль пользователя (None — он ещё не создал зал и ни в одном не работает)
    member = await request.app[DB_KEY].get_membership(data.user.id)
    if member is not None and not member["staff_name"]:
        # Имя для списка сотрудников и журнала берём из Telegram, только если владелец не задал своё
        await request.app[DB_KEY].set_staff_name(data.user.id, _display_name(data.user))
        member = await request.app[DB_KEY].get_membership(data.user.id)
    request["member"] = member
    return await handler(request)


# ---------- права ----------
def _gym_id(request: web.Request) -> int:
    """id зала текущего пользователя; без зала доступ к данным запрещён."""
    member = request["member"]
    if member is None:
        raise ApiError(403, "Сначала создайте зал")
    return member["id"]


def _require_role(request: web.Request, *roles: str) -> int:
    gym_id = _gym_id(request)
    if request["member"]["role"] not in roles:
        raise ApiError(403, "Недостаточно прав")
    return gym_id


def _require_owner(request: web.Request) -> int:
    return _require_role(request, "owner")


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


async def _notify(request: web.Request, user_ids, text: str) -> None:
    notify = request.app.get(NOTIFY_KEY)
    if notify is not None:
        await notify(list(user_ids), text)


async def _audit(request: web.Request, action: str) -> None:
    member, user = request["member"], request["user"]
    await request.app[DB_KEY].add_audit(member["id"], user.id, member["staff_name"] or _display_name(user), action)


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
            "reminder_days": sorted(row["reminder_days"])}


def _group_reminders(body: dict):
    """Время и дни напоминаний группы из запроса; (None, None) — не передавали."""
    if "reminder_time" not in body and "reminder_days" not in body:
        return None, None
    return service.clean_time(body.get("reminder_time")), service.clean_weekdays(body.get("reminder_days"))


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


async def _clean_staff_groups(request: web.Request, role: str, value) -> list[int]:
    if role != "trainer":
        return []
    # Тренера можно добавить и без групп: он сам попросит создать свою группу
    group_ids = service.clean_id_list(value)
    gym_id = _gym_id(request)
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
    gyms = await request.app[DB_KEY].list_memberships(user.id)
    return web.json_response({
        "user": {"id": user.id, "first_name": user.first_name},
        "gym": _gym_json(request["member"]),
        "gyms": [{"id": g["id"], "name": g["name"], "role": g["role"]} for g in gyms],
        "can_create_gym": config.open_registration or user.id in config.admin_ids,
        "free_athletes": config.free_athletes,
    })


async def switch_gym(request: web.Request) -> web.Response:
    """Переключиться на другой зал, в котором пользователь работает."""
    body = await _json_body(request)
    try:
        gym_id = int(body.get("gym_id"))
    except (TypeError, ValueError):
        raise ApiError(400, "Не выбран зал")
    if not await request.app[DB_KEY].set_active_gym(request["user"].id, gym_id):
        raise ApiError(404, "Вы не работаете в этом зале")
    return web.json_response({"ok": True})


async def create_gym(request: web.Request) -> web.Response:
    """Регистрация нового зала: пользователь становится его владельцем (можно и второй зал)."""
    user = request["user"]
    if not (config.open_registration or user.id in config.admin_ids):
        raise ApiError(403, "Регистрация новых залов закрыта — напишите владельцу бота")
    body = await _json_body(request)
    name = service.clean_gym_name(body.get("name"))
    if body.get("accept_terms") is not True:
        raise ApiError(400, "Подтвердите согласие спортсменов на обработку данных")
    settings = GymSettings(config.currency, config.reminder_time, tuple(sorted(config.reminder_days)))
    # Залы владельцев бота — без ограничений
    gym_id = await request.app[DB_KEY].create_gym(user.id, name, settings, _display_name(user),
                                                  free_forever=user.id in config.admin_ids)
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
    others = [u for u in await request.app[DB_KEY].owner_ids(gym_id) if u != request["user"].id]
    await request.app[DB_KEY].delete_gym(gym_id)
    log.info("Пользователь %s удалил зал %s", request["user"].id, gym_id)
    who = request["member"]["staff_name"] or _display_name(request["user"])
    await _notify(request, others, f"{who} удалил зал «{request['member']['name']}» со всеми данными.")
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
    contact = config.support_contact or "владельцу бота через Telegram"
    return web.Response(text=html.replace("{{CONTACT}}", escape(contact)), content_type="text/html")


# ---------- обработчики: спортсмены ----------
async def list_athletes(request: web.Request) -> web.Response:
    db = request.app[DB_KEY]
    gym_id = _gym_id(request)
    on = service.today()
    athletes = [_athlete_json(r, on) for r in await db.list_athletes(gym_id) if _visible(request, r["group_id"])]
    groups = [_group_json(g) for g in await db.list_groups(gym_id) if _visible(request, g["id"])]
    # Доход за месяц видит только владелец
    income = await db.month_income(gym_id, on.replace(day=1), on) if request["member"]["role"] == "owner" else None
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
            where = f" (группа «{other['group_name']}»"
            where += f", {service.fmt_date(other['birth_date'])})" if other["birth_date"] else ")"
        elif other["birth_date"]:
            where = f" ({service.fmt_date(other['birth_date'])})"
    raise ApiError(409, f"Спортсмен «{other['full_name']}» уже есть{where}. Это другой человек с таким же ФИО?",
                   duplicate=True)


async def create_athlete(request: web.Request) -> web.Response:
    db = request.app[DB_KEY]
    gym_id = _gym_id(request)
    if not service.gym_plan(request["member"], service.today()).can_add:
        raise ApiError(402, f"Бесплатно можно вести до {config.free_athletes} спортсменов. "
                            "Владелец зала может оформить подписку: Настройки → Подписка")
    body = await _json_body(request)
    name = service.clean_name(body.get("full_name"))
    birth = service.clean_birth_date(body.get("birth_date"))
    group_id = await _clean_group(request, body.get("group_id"))
    paid_on = service.clean_paid_on(body["paid_on"]) if body.get("paid_on") else None
    amount = service.clean_amount(body.get("amount")) if paid_on else None
    await _check_same_name(request, gym_id, name, None, body)

    athlete_id = await db.add_athlete(gym_id, name, birth, group_id, paid_on, amount)
    await _audit(request, f"Добавлен спортсмен {name}"
                 + (f", оплата с {service.fmt_date(paid_on)}{_money(amount, request)}" if paid_on else ""))
    return web.json_response({"id": athlete_id}, status=201)


async def update_athlete(request: web.Request) -> web.Response:
    db = request.app[DB_KEY]
    gym_id = _gym_id(request)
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
                 + (f" → {name}" if name != old["full_name"] else ""))
    return web.json_response({"ok": True})


async def delete_athlete(request: web.Request) -> web.Response:
    """Удалить спортсмена: владелец и администратор — любого, тренер — только из своих групп
    (чужих _athlete и так не находит). Об удалении тренером сообщаем владельцам."""
    gym_id = _gym_id(request)
    athlete_id = _int_param(request, "id")
    row = await _athlete(request, athlete_id)
    if not await request.app[DB_KEY].delete_athlete(gym_id, athlete_id):
        raise ApiError(404, "Спортсмен не найден")
    await _audit(request, f"Удалён спортсмен {row['full_name']}")
    member = request["member"]
    if member["role"] == "trainer":
        who = member["staff_name"] or _display_name(request["user"])
        group = f" (группа «{row['group_name']}»)" if row.get("group_name") else ""
        owners = [u for u in await request.app[DB_KEY].owner_ids(gym_id) if u != request["user"].id]
        await _notify(request, owners, f"Тренер {who} удалил спортсмена {row['full_name']}{group} "
                                       f"в зале «{member['name']}» вместе с историей оплат.")
    return web.json_response({"ok": True})


# ---------- обработчики: оплаты ----------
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
    await _audit(request, f"Оплата: {row['full_name']}, до {service.fmt_date(paid_until)}{_money(amount, request)}")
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
    await _audit(request, f"Удалена оплата: {owner['full_name']}, месяц с {service.fmt_date(owner['period_start'])}")
    return web.json_response({"ok": True})


# ---------- обработчики: заморозки ----------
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
                          + (f" по {service.fmt_date(end)}" if end else " без даты"))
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
    await _audit(request, f"Разморожен: {owner['full_name']}")
    return web.json_response({"ok": True})


async def delete_freeze(request: web.Request) -> web.Response:
    freeze_id = _int_param(request, "id")
    owner = await _freeze_owner(request, freeze_id)
    if await request.app[DB_KEY].delete_freeze(_gym_id(request), freeze_id) is None:
        raise ApiError(404, "Заморозка не найдена")
    await _audit(request, f"Удалена заморозка: {owner['full_name']}, с {service.fmt_date(owner['start_date'])}")
    return web.json_response({"ok": True})


# ---------- обработчики: группы ----------
async def list_groups(request: web.Request) -> web.Response:
    groups = await request.app[DB_KEY].list_groups(_gym_id(request))
    return web.json_response([_group_json(g) for g in groups if _visible(request, g["id"])])


async def create_group(request: web.Request) -> web.Response:
    """Владелец и администратор создают группу сразу; тренер — заявку, её подтверждает владелец."""
    db = request.app[DB_KEY]
    gym_id = _gym_id(request)
    trainer = request["member"]["role"] == "trainer"
    body = await _json_body(request)
    name = service.clean_group_name(body.get("name"))
    # Напоминания новой группы задают владелец и администратор; иначе — как у зала
    r_time, r_days = (None, None) if trainer else _group_reminders(body)
    group_id = await db.add_group(gym_id, name, requested_by=request["user"].id if trainer else None,
                                  reminder_time=r_time, reminder_days=r_days)
    if group_id is None:
        raise ApiError(409, "Группа с таким названием уже есть")
    if trainer:
        who = request["member"]["staff_name"] or _display_name(request["user"])
        await _audit(request, f"Заявка на группу {name}")
        await _notify(request, await db.owner_ids(gym_id),
                      f"{who} просит создать группу «{name}». Подтвердите: Настройки → Группы.")
        return web.json_response({"id": group_id, "pending": True}, status=201)
    await _audit(request, f"Создана группа {name}")
    return web.json_response({"id": group_id, "pending": False}, status=201)


async def pending_groups(request: web.Request) -> web.Response:
    """Заявки на группы: владельцу и администратору — все, тренеру — его собственные."""
    gym_id = _gym_id(request)
    mine = request["user"].id if request["member"]["role"] == "trainer" else None
    rows = await request.app[DB_KEY].list_pending_groups(gym_id, mine)
    return web.json_response([
        {"id": r["id"], "name": r["name"], "trainer": r["trainer_name"] or f"ID {r['requested_by']}"}
        for r in rows
    ])


async def approve_group(request: web.Request) -> web.Response:
    gym_id = _require_owner(request)
    row = await request.app[DB_KEY].approve_group(gym_id, _int_param(request, "id"))
    if row is None:
        raise ApiError(404, "Заявка не найдена")
    if row == "exists":
        raise ApiError(409, "Группа с таким названием уже есть. Отклоните заявку или переименуйте существующую группу.")
    await _audit(request, f"Подтверждена группа {row['name']}")
    await _notify(request, [row["requested_by"]], f"Группа «{row['name']}» подтверждена — можно добавлять спортсменов.")
    return web.json_response({"ok": True})


async def rename_group(request: web.Request) -> web.Response:
    gym_id = _require_role(request, *MANAGERS)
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
        await _audit(request, f"Группа {old['name']} переименована в {name}")
    if r_time is not None:
        await db.set_group_reminders(gym_id, group_id, r_time, r_days)
        await _audit(request, f"Напоминания группы {name}: "
                     + (f"{service.weekdays_text(r_days)} в {r_time.strftime('%H:%M')}" if r_days else "выключены"))
    return web.json_response({"ok": True})


async def delete_group(request: web.Request) -> web.Response:
    """Удалить группу. Заявку тренера это отклоняет; тренер может отозвать только свою заявку."""
    db = request.app[DB_KEY]
    gym_id = _gym_id(request)
    group_id = _int_param(request, "id")
    group = await db.get_group(gym_id, group_id)
    if group is None:
        raise ApiError(404, "Группа не найдена")
    role = request["member"]["role"]
    own_request = group["status"] == "pending" and group["requested_by"] == request["user"].id
    if role not in MANAGERS and not own_request:
        raise ApiError(403, "Недостаточно прав")
    if not await db.delete_group(gym_id, group_id):
        raise ApiError(404, "Группа не найдена")
    if group["status"] == "pending":
        await _audit(request, f"Отклонена заявка на группу {group['name']}")
        if not own_request:
            await _notify(request, [group["requested_by"]], f"Заявка на группу «{group['name']}» отклонена.")
    else:
        await _audit(request, f"Удалена группа {group['name']}")
    return web.json_response({"ok": True})


# ---------- обработчики: напоминания спортсменам и родителям ----------
async def create_client_link(request: web.Request) -> web.Response:
    athlete_id = _int_param(request, "id")
    row = await _athlete(request, athlete_id)
    token = await request.app[DB_KEY].create_client_link(_gym_id(request), athlete_id)
    if token is None:
        raise ApiError(404, "Спортсмен не найден")
    return web.json_response({"link": f"https://t.me/{request.app[BOT_USERNAME_KEY]}?start=cl_{token}",
                              "name": row["full_name"]}, status=201)


async def remove_client(request: web.Request) -> web.Response:
    athlete_id = _int_param(request, "id")
    row = await _athlete(request, athlete_id)
    if not await request.app[DB_KEY].remove_client(_gym_id(request), athlete_id, _int_param(request, "user_id")):
        raise ApiError(404, "Подписчик не найден")
    await _audit(request, f"Отключены напоминания: {row['full_name']}")
    return web.json_response({"ok": True})


# ---------- обработчики: выгрузка в Excel (владелец) ----------
async def export_excel(request: web.Request) -> web.Response:
    """Собирает Excel-файл и отправляет его владельцу в чат с ботом.
    (Скачивание файлов внутри мини-приложения в Telegram работает не везде.)"""
    gym_id = _require_owner(request)
    send_file = request.app.get(SEND_FILE_KEY)
    if send_file is None:
        raise ApiError(503, "Выгрузка недоступна")
    import export  # openpyxl нужен только здесь
    db = request.app[DB_KEY]
    on = service.today()
    data = export.build_workbook(
        gym_name=request["member"]["name"],
        currency=request["member"]["currency"],
        on=on,
        athletes=await db.list_athletes(gym_id),
        payments=await db.export_payments(gym_id),
    )
    filename = f"oplaty_{on.isoformat()}.xlsx"
    await send_file(request["user"].id, data, filename, f"Выгрузка «{request['member']['name']}» на {service.fmt_date(on)}")
    await _audit(request, "Выгрузка в Excel")
    return web.json_response({"ok": True})


# ---------- обработчики: сотрудники и приглашения (владелец) ----------
async def list_staff(request: web.Request) -> web.Response:
    db = request.app[DB_KEY]
    gym_id = _require_owner(request)
    staff = [
        {"user_id": s["user_id"], "name": s["name"] or f"ID {s['user_id']}", "role": s["role"],
         "group_ids": sorted(s["group_ids"]), "me": s["user_id"] == request["user"].id}
        for s in await db.list_staff(gym_id)
    ]
    invites = [
        {"token": i["token"], "role": i["role"], "group_ids": sorted(i["group_ids"]),
         "expires_at": i["expires_at"].isoformat(), "link": _invite_link(request, i["token"])}
        for i in await db.list_invites(gym_id)
    ]
    return web.json_response({"staff": staff, "invites": invites})


async def _staff_name(request: web.Request, gym_id: int, user_id: int) -> str:
    for s in await request.app[DB_KEY].list_staff(gym_id):
        if s["user_id"] == user_id:
            return s["name"] or f"ID {user_id}"
    raise ApiError(404, "Сотрудник не найден")


async def add_staff(request: web.Request) -> web.Response:
    """Владелец сам добавляет сотрудника по Telegram ID — тот сразу получает доступ к залу."""
    db = request.app[DB_KEY]
    gym_id = _require_owner(request)
    body = await _json_body(request)
    user_id = service.clean_telegram_id(body.get("user_id"))
    name = service.clean_staff_name(body.get("name"))
    role = service.clean_role(body.get("role"), allowed=("admin", "trainer"))
    group_ids = await _clean_staff_groups(request, role, body.get("group_ids"))
    if await db.add_staff(gym_id, user_id, role, group_ids, name, request["user"].id) == "member":
        raise ApiError(409, "Этот человек уже работает в вашем зале")
    await _audit(request, f"Добавлен сотрудник {name} (ID {user_id}): {service.ROLE_NAMES[role]}")
    await _notify(request, [user_id], f"Вас добавили в зал «{request['member']['name']}» "
                                      f"как {service.ROLE_NAMES[role]}. Нажмите /start, чтобы открыть приложение.")
    return web.json_response({"ok": True}, status=201)


async def update_staff(request: web.Request) -> web.Response:
    gym_id = _require_owner(request)
    user_id = _int_param(request, "user_id")
    name = await _staff_name(request, gym_id, user_id)
    body = await _json_body(request)
    role = service.clean_role(body.get("role"))
    group_ids = await _clean_staff_groups(request, role, body.get("group_ids"))
    new_name = service.clean_staff_name(body["name"]) if body.get("name") else None
    result = await request.app[DB_KEY].update_staff(gym_id, user_id, role, group_ids, new_name)
    if result == "not_found":
        raise ApiError(404, "Сотрудник не найден")
    if result == "last_owner":
        raise ApiError(409, "В зале должен остаться хотя бы один владелец")
    await _audit(request, f"{name}: роль «{service.ROLE_NAMES[role]}»")
    return web.json_response({"ok": True})


async def remove_staff(request: web.Request) -> web.Response:
    gym_id = _require_owner(request)
    user_id = _int_param(request, "user_id")
    name = await _staff_name(request, gym_id, user_id)
    result = await request.app[DB_KEY].remove_staff(gym_id, user_id)
    if result == "not_found":
        raise ApiError(404, "Сотрудник не найден")
    if result == "last_owner":
        raise ApiError(409, "В зале должен остаться хотя бы один владелец")
    await _audit(request, f"{name} удалён из зала")
    return web.json_response({"ok": True})


async def create_invite(request: web.Request) -> web.Response:
    gym_id = _require_owner(request)
    body = await _json_body(request)
    role = service.clean_role(body.get("role"), allowed=("admin", "trainer"))
    group_ids = await _clean_staff_groups(request, role, body.get("group_ids"))
    token = await request.app[DB_KEY].create_invite(gym_id, role, group_ids, request["user"].id)
    await _audit(request, f"Создано приглашение: {service.ROLE_NAMES[role]}")
    return web.json_response({"token": token, "link": _invite_link(request, token)}, status=201)


async def revoke_invite(request: web.Request) -> web.Response:
    gym_id = _require_owner(request)
    if not await request.app[DB_KEY].revoke_invite(gym_id, request.match_info["token"]):
        raise ApiError(404, "Приглашение не найдено или уже использовано")
    return web.json_response({"ok": True})


async def list_audit(request: web.Request) -> web.Response:
    gym_id = _require_owner(request)
    rows = await request.app[DB_KEY].list_audit(gym_id)
    return web.json_response([
        {"id": r["id"], "actor": r["actor"] or f"ID {r['user_id']}", "action": r["action"],
         "at": r["created_at"].astimezone(config.tz).strftime("%d.%m.%Y %H:%M")}
        for r in rows
    ])


def create_app(db: Database, on_gym_created=None, bot_username: str = "bot", send_file=None,
               create_invoice=None, notify=None) -> web.Application:
    app = web.Application(middlewares=[errors_middleware, auth_middleware], client_max_size=64 * 1024)
    app[DB_KEY] = db
    app[GYM_CREATED_KEY] = on_gym_created
    app[BOT_USERNAME_KEY] = bot_username
    app[SEND_FILE_KEY] = send_file
    app[INVOICE_KEY] = create_invoice
    app[NOTIFY_KEY] = notify
    app[READ_LIMIT_KEY] = RateLimiter(READ_LIMIT_PER_MIN)
    app[WRITE_LIMIT_KEY] = RateLimiter(WRITE_LIMIT_PER_MIN)
    app.router.add_get("/", index)
    app.router.add_get("/health", lambda _: web.Response(text="ok"))  # для проверок хостинга
    app.router.add_get("/privacy", privacy)
    app.router.add_static("/static/", WEBAPP_DIR)
    app.router.add_get("/api/me", me)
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
    app.router.add_put("/api/groups/{id}", rename_group)
    app.router.add_delete("/api/groups/{id}", delete_group)
    app.router.add_get("/api/staff", list_staff)
    app.router.add_post("/api/staff", add_staff)
    app.router.add_put("/api/staff/{user_id}", update_staff)
    app.router.add_delete("/api/staff/{user_id}", remove_staff)
    app.router.add_post("/api/invites", create_invite)
    app.router.add_delete("/api/invites/{token}", revoke_invite)
    app.router.add_get("/api/audit", list_audit)
    return app
