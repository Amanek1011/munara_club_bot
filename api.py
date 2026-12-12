"""HTTP-сервер мини-приложения: статика + REST API.

Каждый запрос к /api/ должен содержать заголовок
    Authorization: tma <Telegram.WebApp.initData>
Подпись initData проверяется токеном бота. Дальше по Telegram ID ищется зал пользователя:
все запросы к данным выполняются только в его зале (gym_id), чужие данные недоступны.
"""
import logging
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
INIT_DATA_MAX_AGE = timedelta(hours=24)

DB_KEY = web.AppKey("db", Database)
# Необязательный обработчик «создан новый зал» (бот уведомляет владельцев бота)
GYM_CREATED_KEY = web.AppKey("on_gym_created", object)


class ApiError(Exception):
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status
        self.message = message


def _json_error(status: int, message: str) -> web.Response:
    return web.json_response({"error": message}, status=status)


@web.middleware
async def errors_middleware(request: web.Request, handler):
    try:
        response = await handler(request)
    except ApiError as e:
        return _json_error(e.status, e.message)
    except service.ValidationError as e:
        return _json_error(400, str(e))
    except web.HTTPException:
        raise
    except Exception:
        log.exception("Ошибка при обработке %s %s", request.method, request.path)
        return _json_error(500, "Внутренняя ошибка сервера")
    if not request.path.startswith("/api/"):
        # Telegram агрессивно кэширует мини-приложения — пусть всегда перепроверяет
        response.headers["Cache-Control"] = "no-cache"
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
        raise ApiError(401, "Сессия устарела, откройте приложение заново")

    if data.user is None:
        raise ApiError(403, "Нет доступа")

    request["user"] = data.user
    # Зал и роль пользователя (None — он ещё не создал зал и ни в одном не работает)
    request["member"] = await request.app[DB_KEY].get_membership(data.user.id)
    return await handler(request)


def _gym_id(request: web.Request) -> int:
    """id зала текущего пользователя; без зала доступ к данным запрещён."""
    member = request["member"]
    if member is None:
        raise ApiError(403, "Сначала создайте зал")
    return member["id"]


def _require_owner(request: web.Request) -> int:
    gym_id = _gym_id(request)
    if request["member"]["role"] != "owner":
        raise ApiError(403, "Менять настройки зала может только владелец")
    return gym_id


# ---------- сериализация ----------
def _iso(d: date | None) -> str | None:
    return d.isoformat() if d else None


def _amount(a: Decimal | None) -> float | None:
    return float(a) if a is not None else None


def _freeze_json(f: service.Freeze | None, on: date) -> dict | None:
    if f is None:
        return None
    return {"id": f.id, "start": _iso(f.start), "end": _iso(f.end), "days": f.days(on),
            "active": f.is_active(on)}


def _athlete_json(row, on: date) -> dict:
    st = service.payment_status(row["last_payment"], on, row["freezes"])
    # С какого дня начнётся новый месяц при нажатии «Оплатил»
    next_start = st.paid_until or on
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
    }


def _gym_json(member) -> dict | None:
    if member is None:
        return None
    return {
        "id": member["id"],
        "name": member["name"],
        "role": member["role"],
        "currency": member["currency"],
        "reminder_time": member["reminder_time"].strftime("%H:%M"),
        "reminder_days": sorted(member["reminder_days"]),
    }


def _group_json(row) -> dict:
    return {"id": row["id"], "name": row["name"], "athletes": row["athletes"]}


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


async def _clean_group(db: Database, gym_id: int, value) -> int | None:
    group_id = service.clean_group_id(value)
    if group_id is not None and not await db.group_exists(gym_id, group_id):
        raise ApiError(400, "Группа не найдена — обновите приложение")
    return group_id


# ---------- обработчики ----------
async def index(request: web.Request) -> web.FileResponse:
    return web.FileResponse(WEBAPP_DIR / "index.html")


async def me(request: web.Request) -> web.Response:
    """Кто я и в каком зале. Мини-приложение вызывает это первым."""
    user = request["user"]
    return web.json_response({
        "user": {"id": user.id, "first_name": user.first_name},
        "gym": _gym_json(request["member"]),
        "can_create_gym": config.open_registration or user.id in config.admin_ids,
    })


async def create_gym(request: web.Request) -> web.Response:
    """Регистрация нового зала: пользователь становится его владельцем."""
    user = request["user"]
    if request["member"] is not None:
        raise ApiError(409, "Вы уже работаете в зале")
    if not (config.open_registration or user.id in config.admin_ids):
        raise ApiError(403, "Регистрация новых залов закрыта — напишите владельцу бота")
    body = await _json_body(request)
    name = service.clean_gym_name(body.get("name"))
    settings = GymSettings(config.currency, config.reminder_time, tuple(sorted(config.reminder_days)))
    gym_id = await request.app[DB_KEY].create_gym(user.id, name, settings)
    if gym_id is None:
        raise ApiError(409, "Вы уже работаете в зале")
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
        service.clean_currency(body.get("currency")),
        service.clean_time(body.get("reminder_time")),
        service.clean_weekdays(body.get("reminder_days")),
    )
    return web.json_response({"ok": True})


async def list_athletes(request: web.Request) -> web.Response:
    db = request.app[DB_KEY]
    gym_id = _gym_id(request)
    on = service.today()
    athletes = [_athlete_json(r, on) for r in await db.list_athletes(gym_id)]
    groups = [_group_json(g) for g in await db.list_groups(gym_id)]
    income = await db.month_income(gym_id, on.replace(day=1), on)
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
    row = await db.get_athlete(gym_id, athlete_id)
    if row is None:
        raise ApiError(404, "Спортсмен не найден")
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
        }
        for p in await db.list_payments(gym_id, athlete_id)
    ]
    return web.json_response(data)


async def create_athlete(request: web.Request) -> web.Response:
    db = request.app[DB_KEY]
    gym_id = _gym_id(request)
    body = await _json_body(request)
    name = service.clean_name(body.get("full_name"))
    birth = service.clean_birth_date(body.get("birth_date"))
    group_id = await _clean_group(db, gym_id, body.get("group_id"))
    paid_on = service.clean_paid_on(body["paid_on"]) if body.get("paid_on") else None
    amount = service.clean_amount(body.get("amount")) if paid_on else None

    athlete_id = await db.add_athlete(gym_id, name, birth, group_id, paid_on, amount)
    log.info("Пользователь %s добавил спортсмена %s (%s)", request["user"].id, athlete_id, name)
    return web.json_response({"id": athlete_id}, status=201)


async def update_athlete(request: web.Request) -> web.Response:
    db = request.app[DB_KEY]
    gym_id = _gym_id(request)
    athlete_id = _int_param(request, "id")
    body = await _json_body(request)
    name = service.clean_name(body.get("full_name"))
    birth = service.clean_birth_date(body.get("birth_date"))
    group_id = await _clean_group(db, gym_id, body.get("group_id"))
    if not await db.update_athlete(gym_id, athlete_id, name, birth, group_id):
        raise ApiError(404, "Спортсмен не найден")
    return web.json_response({"ok": True})


async def delete_athlete(request: web.Request) -> web.Response:
    db = request.app[DB_KEY]
    athlete_id = _int_param(request, "id")
    if not await db.delete_athlete(_gym_id(request), athlete_id):
        raise ApiError(404, "Спортсмен не найден")
    log.info("Пользователь %s удалил спортсмена %s", request["user"].id, athlete_id)
    return web.json_response({"ok": True})


async def renew_athlete(request: web.Request) -> web.Response:
    """Кнопка «Оплатил»: +1 месяц к текущему сроку, дата цикла не сбивается."""
    db = request.app[DB_KEY]
    gym_id = _gym_id(request)
    athlete_id = _int_param(request, "id")
    body = await _json_body(request) if request.can_read_body else {}
    if "amount" in body:
        amount = service.clean_amount(body["amount"])
    else:
        amount = await db.last_amount(gym_id, athlete_id)  # та же сумма, что в прошлый раз
    result = await db.renew(gym_id, athlete_id, service.today(), amount)
    if result is None:
        raise ApiError(404, "Спортсмен не найден")
    payment_id, period_start = result
    return web.json_response({
        "id": payment_id,
        "period_start": _iso(period_start),
        "paid_until": _iso(service.add_months(period_start, service.PAID_MONTHS)),
    }, status=201)


async def create_payment(request: web.Request) -> web.Response:
    """Оплата с выбранным началом периода (например, чтобы сдвинуть цикл после перерыва)."""
    db = request.app[DB_KEY]
    athlete_id = _int_param(request, "id")
    body = await _json_body(request)
    if body.get("period_start"):
        period_start = service.clean_period_start(body["period_start"])
        paid_on = service.clean_paid_on(body["paid_on"]) if body.get("paid_on") else service.today()
    else:
        paid_on = service.clean_paid_on(body.get("paid_on"))
        period_start = paid_on
    amount = service.clean_amount(body.get("amount"))
    payment_id = await db.add_payment(_gym_id(request), athlete_id, paid_on, period_start, amount)
    if payment_id is None:
        raise ApiError(404, "Спортсмен не найден")
    return web.json_response({"id": payment_id}, status=201)


async def delete_payment(request: web.Request) -> web.Response:
    db = request.app[DB_KEY]
    payment_id = _int_param(request, "id")
    if await db.delete_payment(_gym_id(request), payment_id) is None:
        raise ApiError(404, "Оплата не найдена")
    return web.json_response({"ok": True})


# ---------- заморозки ----------
async def create_freeze(request: web.Request) -> web.Response:
    """Заморозить абонемент: {start, end} — end (день возвращения) можно не указывать."""
    db = request.app[DB_KEY]
    athlete_id = _int_param(request, "id")
    body = await _json_body(request)
    start = service.parse_date(body.get("start"), "дату начала заморозки")
    end = service.parse_date(body.get("end"), "дату возвращения", required=False)
    freeze_id = await db.add_freeze(_gym_id(request), athlete_id, start, end, service.today())
    if freeze_id is None:
        raise ApiError(404, "Спортсмен не найден")
    log.info("Пользователь %s заморозил спортсмена %s: %s — %s", request["user"].id, athlete_id, start, end)
    return web.json_response({"id": freeze_id}, status=201)


async def stop_freeze(request: web.Request) -> web.Response:
    """Разморозить сегодня."""
    if await request.app[DB_KEY].stop_freeze(_gym_id(request), _int_param(request, "id"), service.today()) is None:
        raise ApiError(404, "Заморозка не найдена")
    return web.json_response({"ok": True})


async def delete_freeze(request: web.Request) -> web.Response:
    if await request.app[DB_KEY].delete_freeze(_gym_id(request), _int_param(request, "id")) is None:
        raise ApiError(404, "Заморозка не найдена")
    return web.json_response({"ok": True})


# ---------- группы ----------
async def list_groups(request: web.Request) -> web.Response:
    return web.json_response([_group_json(g) for g in await request.app[DB_KEY].list_groups(_gym_id(request))])


async def create_group(request: web.Request) -> web.Response:
    body = await _json_body(request)
    name = service.clean_group_name(body.get("name"))
    group_id = await request.app[DB_KEY].add_group(_gym_id(request), name)
    if group_id is None:
        raise ApiError(409, "Группа с таким названием уже есть")
    return web.json_response({"id": group_id}, status=201)


async def rename_group(request: web.Request) -> web.Response:
    group_id = _int_param(request, "id")
    body = await _json_body(request)
    name = service.clean_group_name(body.get("name"))
    result = await request.app[DB_KEY].rename_group(_gym_id(request), group_id, name)
    if result is None:
        raise ApiError(409, "Группа с таким названием уже есть")
    if not result:
        raise ApiError(404, "Группа не найдена")
    return web.json_response({"ok": True})


async def delete_group(request: web.Request) -> web.Response:
    group_id = _int_param(request, "id")
    if not await request.app[DB_KEY].delete_group(_gym_id(request), group_id):
        raise ApiError(404, "Группа не найдена")
    return web.json_response({"ok": True})


def create_app(db: Database, on_gym_created=None) -> web.Application:
    app = web.Application(middlewares=[errors_middleware, auth_middleware], client_max_size=64 * 1024)
    app[DB_KEY] = db
    app[GYM_CREATED_KEY] = on_gym_created
    app.router.add_get("/", index)
    app.router.add_get("/health", lambda _: web.Response(text="ok"))  # для проверок хостинга
    app.router.add_static("/static/", WEBAPP_DIR)
    app.router.add_get("/api/me", me)
    app.router.add_post("/api/gyms", create_gym)
    app.router.add_put("/api/gym", update_gym)
    app.router.add_get("/api/athletes", list_athletes)
    app.router.add_post("/api/athletes", create_athlete)
    app.router.add_get("/api/athletes/{id}", get_athlete)
    app.router.add_put("/api/athletes/{id}", update_athlete)
    app.router.add_delete("/api/athletes/{id}", delete_athlete)
    app.router.add_post("/api/athletes/{id}/renew", renew_athlete)
    app.router.add_post("/api/athletes/{id}/payments", create_payment)
    app.router.add_delete("/api/payments/{id}", delete_payment)
    app.router.add_post("/api/athletes/{id}/freezes", create_freeze)
    app.router.add_post("/api/freezes/{id}/stop", stop_freeze)
    app.router.add_delete("/api/freezes/{id}", delete_freeze)
    app.router.add_get("/api/groups", list_groups)
    app.router.add_post("/api/groups", create_group)
    app.router.add_put("/api/groups/{id}", rename_group)
    app.router.add_delete("/api/groups/{id}", delete_group)
    return app
