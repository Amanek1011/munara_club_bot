"""Точка входа: Telegram-бот + веб-сервер мини-приложения + напоминания."""
import asyncio
import hashlib
import logging
import time as monotonic_clock
from datetime import datetime, timedelta

from aiogram import Bot, Dispatcher, F, Router
from aiogram.exceptions import TelegramAPIError
from aiogram.filters import Command, CommandObject, CommandStart
from aiogram.types import (
    BotCommand,
    BufferedInputFile,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    LabeledPrice,
    MenuButtonDefault,
    MenuButtonWebApp,
    Message,
    PreCheckoutQuery,
    WebAppInfo,
)
from aiogram.webhook.aiohttp_server import SimpleRequestHandler
from aiohttp import ClientSession, ClientTimeout, web

import backup
import service
from api import create_app
from config import config
from db import Database, GymSettings

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
log = logging.getLogger("bot")

bot = Bot(token=config.token)
dp = Dispatcher()
db = Database(**config.db_params)

router = Router(name="main")


def app_keyboard(text: str = "Открыть приложение") -> InlineKeyboardMarkup | None:
    if not config.webapp_url:
        return None
    return InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text=text, web_app=WebAppInfo(url=config.webapp_url))
    ]])


def can_create_gym(user_id: int) -> bool:
    return config.open_registration or user_id in config.admin_ids


def display_name(user) -> str:
    name = " ".join(filter(None, [user.first_name, user.last_name])) or str(user.id)
    if user.username:
        name += f" (@{user.username})"
    return name[:100]


@router.message(CommandStart(deep_link=True, magic=F.args.startswith("inv_")))
async def join_by_invite(message: Message, command: CommandObject) -> None:
    """Сотрудник открыл ссылку-приглашение t.me/<бот>?start=inv_<token>."""
    user = message.from_user
    status, data = await db.accept_invite(command.args[4:], user.id, display_name(user))
    if status == "member":
        await message.answer(f"Вы уже работаете в зале «{data['gym_name']}».", reply_markup=app_keyboard())
        return
    if status == "invalid":
        await message.answer(
            "Ссылка-приглашение недействительна: она уже использована, отозвана или истекла (действует 7 дней). "
            "Попросите владельца зала прислать новую."
        )
        return
    role = service.ROLE_NAMES[data["role"]]
    many = len(await db.list_memberships(user.id)) > 1
    await message.answer(
        f"Готово! Вы — {role} в зале «{data['gym_name']}».\n"
        + ("Другие ваши залы переключаются в приложении: Настройки → Мои залы.\n" if many else "")
        + "Откройте приложение:",
        reply_markup=app_keyboard(),
    )
    for owner_id in await db.owner_ids(data["gym_id"]):
        try:
            await bot.send_message(owner_id, f"{display_name(user)} присоединился к залу как {role}.")
        except TelegramAPIError as e:
            log.warning("Не удалось уведомить владельца %s: %s", owner_id, e)


@router.message(CommandStart(deep_link=True, magic=F.args.startswith("cl_")))
async def subscribe_client(message: Message, command: CommandObject) -> None:
    """Спортсмен или родитель открыл ссылку t.me/<бот>?start=cl_<token> — подписка на напоминания."""
    user = message.from_user
    row = await db.link_client(command.args[3:], user.id, display_name(user))
    if row is None:
        await message.answer("Ссылка недействительна или устарела. Попросите в зале прислать новую.")
        return
    await message.answer(
        f"Готово! Бот будет напоминать об оплате абонемента: {row['full_name']}, зал «{row['gym_name']}».\n\n"
        + await client_status_text(user.id)
        + "\n\nОтписаться: /stop"
    )


async def client_status_text(user_id: int) -> str:
    """Статус абонементов, на которые подписан спортсмен или родитель."""
    on = service.today()
    lines = []
    for c in await db.client_athletes(user_id):
        a = await db.get_athlete(c["gym_id"], c["id"])
        if a is None:
            continue
        st = service.athlete_status(a, on)
        if st.code == "none":
            text = "оплат пока нет"
        elif st.code == "frozen":
            text = f"абонемент заморожен, оплачено до {service.fmt_date(st.paid_until)}"
        elif st.code == "overdue":
            text = f"абонемент закончился {service.fmt_date(st.paid_until)}"
        else:
            text = f"оплачено до {service.fmt_date(st.paid_until)}"
        lines.append(f"• {a['full_name']} ({c['gym_name']}): {text}")
    return "\n".join(lines)


@router.message(Command("stop"))
async def unsubscribe(message: Message) -> None:
    removed = await db.unsubscribe_client(message.from_user.id)
    await message.answer("Напоминания об оплате отключены." if removed else "Вы не подписаны на напоминания.")


@router.message(CommandStart())
async def start(message: Message) -> None:
    if not config.webapp_url:
        await message.answer("WEBAPP_URL не задан в .env — мини-приложение недоступно.")
        return
    member = await db.get_membership(message.from_user.id)
    if member is None and (status := await client_status_text(message.from_user.id)):
        # Спортсмен или родитель: показываем его абонементы
        await message.answer(f"Ваши абонементы:\n{status}\n\nОтписаться от напоминаний: /stop")
        return
    if member is not None:
        gyms = await db.list_memberships(message.from_user.id)
        await message.answer(
            (f"Учёт оплат зала «{member['name']}»." if len(gyms) == 1 else
             "Ваши залы: " + ", ".join(f"«{g['name']}»" for g in gyms)
             + f".\nСейчас открыт «{member['name']}», переключить: Настройки → Мои залы.")
            + "\nВсё делается в приложении:",
            reply_markup=app_keyboard(),
        )
    elif can_create_gym(message.from_user.id):
        await message.answer(
            "Здравствуйте! Здесь можно вести учёт оплат спортсменов своего зала: "
            "кто оплатил, у кого заканчивается абонемент, заморозки и напоминания должников.\n\n"
            "Создайте свой зал — это займёт минуту:",
            reply_markup=app_keyboard("Создать зал"),
        )
    else:
        # Доступ только по приглашению: ссылкой или по ID, который владелец зала добавил сам
        await message.answer(
            "Этот бот работает только по приглашению.\n\n"
            f"Ваш Telegram ID: <code>{message.from_user.id}</code>\n"
            "Отправьте его владельцу зала: @Maniabek или на номер в ватсап 0702006028 — он добавит вас в «Настройки → Сотрудники», "
            "или попросите у него ссылку-приглашение.",
            parse_mode="HTML",
        )


@router.message(Command("remind"))
async def remind_now(message: Message) -> None:
    member = await db.get_membership(message.from_user.id)
    if member is None:
        await message.answer("Сначала создайте зал: /start")
        return
    athletes = visible_athletes(await db.list_athletes(member["id"]), member["role"], member["group_ids"])
    text = service.build_reminder_text(athletes, service.today())
    await message.answer(text or "Все оплаты в порядке.", reply_markup=app_keyboard())


def visible_athletes(athletes, role: str, group_ids) -> list:
    """Тренер видит (и получает в напоминаниях) только свои группы."""
    if role != "trainer":
        return athletes
    allowed = set(group_ids)
    return [a for a in athletes if a["group_id"] in allowed]


@router.message(Command("stats"), F.from_user.id.in_(config.admin_ids))
async def stats(message: Message) -> None:
    """Сводка по всем залам — только для владельцев бота (ADMIN_ID)."""
    st = await db.stats()
    await message.answer(
        f"Залов: {st['gyms']}\nСпортсменов: {st['athletes']}\nОплат в этом месяце: {st['payments']}"
    )


# ---------- подписка зала (Telegram Stars) ----------
PLAN_PAYLOAD = "plan:"


async def create_invoice(gym_id: int, user_id: int) -> str:
    """Ссылка на счёт в звёздах Telegram — мини-приложение открывает её через openInvoice."""
    gym = await db.get_gym(gym_id)
    return await bot.create_invoice_link(
        title=f"Подписка на {config.plan_days} дней",
        description=f"Зал «{gym['name']}»: учёт без ограничения числа спортсменов",
        payload=f"{PLAN_PAYLOAD}{gym_id}",
        currency="XTR",  # Telegram Stars: provider_token не нужен
        prices=[LabeledPrice(label=f"{config.plan_days} дней", amount=config.plan_price_stars)],
    )


@router.pre_checkout_query()
async def pre_checkout(query: PreCheckoutQuery) -> None:
    """Telegram спрашивает перед списанием, можно ли принять оплату."""
    ok = False
    if query.invoice_payload.startswith(PLAN_PAYLOAD) and query.currency == "XTR":
        try:
            ok = await db.get_gym(int(query.invoice_payload[len(PLAN_PAYLOAD):])) is not None
        except ValueError:
            ok = False
    if ok:
        await query.answer(ok=True)
    else:
        await query.answer(ok=False, error_message="Зал не найден — откройте приложение заново")


@router.message(F.successful_payment)
async def successful_payment(message: Message) -> None:
    pay = message.successful_payment
    gym_id = int(pay.invoice_payload[len(PLAN_PAYLOAD):])
    until = await db.extend_plan(
        gym_id, config.plan_days, service.today(), source="stars", user_id=message.from_user.id,
        stars=pay.total_amount, charge_id=pay.telegram_payment_charge_id,
    )
    if until is None:
        log.warning("Платёж %s уже учтён или зал %s удалён", pay.telegram_payment_charge_id, gym_id)
        return
    log.info("Зал %s оплатил подписку до %s (%s ⭐)", gym_id, until, pay.total_amount)
    await message.answer(
        f"Спасибо! Подписка оплачена до {service.fmt_date(until)} включительно.",
        reply_markup=app_keyboard(),
    )
    await notify_admins(f"💫 Зал id {gym_id} оплатил подписку: {pay.total_amount} ⭐, до {service.fmt_date(until)}.\n"
                        f"Платёж: {pay.telegram_payment_charge_id}, пользователь {message.from_user.id}")


@router.message(Command("paysupport"))
async def pay_support(message: Message) -> None:
    """Обязательная по правилам Telegram команда поддержки по платежам."""
    contact = config.support_contact or "владельцу бота"
    await message.answer(
        f"Вопросы по оплате подписки и возврату звёзд: напишите {contact}. "
        "Укажите название зала и дату оплаты.\n\n"
        f"Подписка: {config.plan_price_stars} ⭐ за {config.plan_days} дней, бесплатно — "
        f"до {config.free_athletes} спортсменов.\nУсловия и политика конфиденциальности: /terms"
    )


@router.message(Command("terms"))
async def terms(message: Message) -> None:
    if config.webapp_url:
        await message.answer(f"Политика конфиденциальности и условия: {config.webapp_url}/privacy")
    else:
        await message.answer("Политика конфиденциальности пока не опубликована.")


# ---------- команды владельца бота ----------
@router.message(Command("gyms"), F.from_user.id.in_(config.admin_ids))
async def list_gyms_cmd(message: Message) -> None:
    on = service.today()
    lines = []
    for g in await db.list_gyms():
        plan = service.gym_plan(g, on)
        state = {"unlimited": "без ограничений", "free": "бесплатный",
                 "paid": f"до {service.fmt_date(plan.until)}"}[plan.kind]
        lines.append(f"{g['id']}. {g['name']} — {g['athletes_count']} чел., {state}")
    text = "\n".join(lines) or "Залов пока нет"
    await message.answer(text[:4000] + "\n\n/grant id дней · /free id on|off · /refund user_id charge_id")


@router.message(Command("backup"), F.from_user.id.in_(config.admin_ids))
async def backup_cmd(message: Message) -> None:
    """Резервная копия базы прямо сейчас (обычно приходит сама раз в день)."""
    await send_backup([message.from_user.id])


@router.message(Command("grant"), F.from_user.id.in_(config.admin_ids))
async def grant(message: Message, command: CommandObject) -> None:
    """Продлить подписку вручную (оплата наличными, переводом, пилотный зал): /grant 5 30"""
    try:
        gym_id, days = (int(x) for x in (command.args or "").split())
        if not 1 <= days <= 3660:
            raise ValueError
    except ValueError:
        await message.answer("Формат: /grant <id зала> <дней>, например /grant 5 30")
        return
    until = await db.extend_plan(gym_id, days, service.today(), source="manual", user_id=message.from_user.id)
    if until is None:
        await message.answer("Зал не найден")
        return
    await message.answer(f"Зал {gym_id}: подписка до {service.fmt_date(until)}")
    for owner_id in await db.owner_ids(gym_id):
        try:
            await bot.send_message(owner_id, f"Подписка зала продлена до {service.fmt_date(until)} включительно.")
        except TelegramAPIError as e:
            log.warning("Не удалось уведомить владельца %s: %s", owner_id, e)


@router.message(Command("free"), F.from_user.id.in_(config.admin_ids))
async def free_forever(message: Message, command: CommandObject) -> None:
    """Зал без ограничений навсегда (или снять это): /free 5 on"""
    parts = (command.args or "").split()
    if len(parts) != 2 or not parts[0].isdigit() or parts[1] not in ("on", "off"):
        await message.answer("Формат: /free <id зала> on|off")
        return
    if not await db.set_free_forever(int(parts[0]), parts[1] == "on"):
        await message.answer("Зал не найден")
        return
    await message.answer(f"Зал {parts[0]}: {'без ограничений' if parts[1] == 'on' else 'обычный тариф'}")


@router.message(Command("refund"), F.from_user.id.in_(config.admin_ids))
async def refund(message: Message, command: CommandObject) -> None:
    """Вернуть звёзды за платёж: /refund <user_id> <charge_id> (из уведомления об оплате).
    Срок подписки не меняется — при необходимости поправьте его вручную."""
    parts = (command.args or "").split()
    if len(parts) != 2 or not parts[0].isdigit():
        await message.answer("Формат: /refund <user_id> <charge_id>")
        return
    try:
        await bot.refund_star_payment(user_id=int(parts[0]), telegram_payment_charge_id=parts[1])
    except TelegramAPIError as e:
        await message.answer(f"Не удалось вернуть: {e.message}")
        return
    await message.answer("Звёзды возвращены.")


async def notify_admins(text: str) -> None:
    for admin_id in config.admin_ids:
        try:
            await bot.send_message(admin_id, text)
        except TelegramAPIError as e:
            log.warning("Не удалось уведомить %s: %s", admin_id, e)


@router.message()
async def fallback(message: Message) -> None:
    await start(message)


async def notify_gym_created(gym_id: int, name: str, user) -> None:
    """Владельцы бота узнают о каждом новом зале."""
    who = f"@{user.username}" if user.username else user.first_name
    for admin_id in config.admin_ids:
        if admin_id == user.id:
            continue
        try:
            await bot.send_message(admin_id, f"Новый зал: «{name}» (id {gym_id}), владелец {who}, ID {user.id}")
        except TelegramAPIError as e:
            log.warning("Не удалось уведомить %s о новом зале: %s", admin_id, e)


# ---------- напоминания ----------
def reminder_due(now: datetime, settings) -> bool:
    """Сегодня у группы (или зала) день напоминаний и время уже наступило."""
    return now.weekday() in settings["reminder_days"] and now.time() >= settings["reminder_time"]


async def reminder_buckets(gym) -> list[tuple[int | None, object]]:
    """У каждой группы свои время и дни напоминаний; спортсмены без группы — по настройкам зала."""
    return [(g["id"], g) for g in await db.list_groups(gym["id"])] + [(None, gym)]


def _claim_key(kind: str, group_id: int | None) -> str:
    # Для спортсменов без группы — прежний ключ, чтобы после обновления не было повтора
    return kind if group_id is None else f"{kind}_group{group_id}"


async def send_gym_reminder(gym, today, group_ids: set | None = None) -> None:
    """Список должников сотрудникам. group_ids — только эти группы (None в наборе — без группы)."""
    athletes = await db.list_athletes(gym["id"])
    if group_ids is not None:
        athletes = [a for a in athletes if a["group_id"] in group_ids]
    for member in await db.list_staff(gym["id"]):
        # Каждому — свой список: тренеру только его группы
        text = service.build_reminder_text(visible_athletes(athletes, member["role"], member["group_ids"]), today)
        if text is None:
            continue
        text = f"Зал «{gym['name']}»\n\n{text}"  # человек может работать в нескольких залах
        try:
            await bot.send_message(member["user_id"], text, reply_markup=app_keyboard())
        except TelegramAPIError as e:
            # Например, сотрудник заблокировал бота — остальным всё равно отправляем
            log.warning("Не удалось отправить напоминание %s: %s", member["user_id"], e)


async def send_client_reminders(gym, today, group_ids: set | None = None) -> None:
    """Напоминания спортсменам и родителям: каждое — один раз за период."""
    subscribers = await db.clients_by_athlete(gym["id"])
    if not subscribers:
        return
    for a in await db.list_athletes(gym["id"]):
        if group_ids is not None and a["group_id"] not in group_ids:
            continue
        users = subscribers.get(a["id"])
        if not users:
            continue
        notice = service.client_notice({**a, "gym_name": gym["name"]}, today)
        if notice is None or not await db.claim_notice(a["id"], notice[0]):
            continue
        for user_id in users:
            try:
                await bot.send_message(user_id, notice[1] + "\n\nОтписаться: /stop")
            except TelegramAPIError as e:
                log.warning("Не удалось напомнить подписчику %s: %s", user_id, e)


async def send_plan_notice(gym, today) -> None:
    """Владельцам: подписка заканчивается через 3 дня, сегодня или уже закончилась."""
    plan = service.gym_plan(gym, today)
    until = gym["plan_until"]
    if gym["free_forever"] or until is None or config.free_athletes <= 0:
        return
    left = (until - today).days
    if left in (3, 0):
        text = (f"Подписка зала «{gym['name']}» оплачена до {service.fmt_date(until)} включительно. "
                "Продлить: Настройки → Подписка.")
    elif left == -1 and plan.athletes > config.free_athletes:
        text = (f"Подписка зала «{gym['name']}» закончилась. Все данные сохранены, но добавлять новых "
                f"спортсменов можно, только пока их не больше {config.free_athletes}. Продлить: Настройки → Подписка.")
    else:
        return
    for owner_id in await db.owner_ids(gym["id"]):
        try:
            await bot.send_message(owner_id, text, reply_markup=app_keyboard())
        except TelegramAPIError as e:
            log.warning("Не удалось уведомить владельца %s: %s", owner_id, e)


async def notify_users(user_ids, text: str) -> None:
    """Сообщения из мини-приложения (заявки на группы и т. п.). Если человек ещё не запускал
    бота, Telegram не даст ему написать — это не ошибка."""
    for user_id in user_ids:
        try:
            await bot.send_message(user_id, text, reply_markup=app_keyboard())
        except TelegramAPIError as e:
            log.info("Не удалось написать %s: %s", user_id, e)


async def send_file(user_id: int, data: bytes, filename: str, caption: str) -> None:
    await bot.send_document(user_id, BufferedInputFile(data, filename=filename), caption=caption)


async def check_gym_reminders(gym, now: datetime, buckets=None, done: set | None = None) -> None:
    """Всё, что пора отправить по залу: должники сотрудникам, напоминания родителям, подписка.

    buckets — расписание зала из памяти (None — прочитать из базы). done — отметки «сегодня уже
    отправлено» в памяти: по ним база не трогается вовсе. Окончательная отметка всё равно в базе
    (claim_reminder), так что после перезапуска ничего не уйдёт дважды."""
    today = now.date()
    if buckets is None:
        buckets = await reminder_buckets(gym)

    async def claim(key: str) -> bool:
        mark = (gym["id"], key, today)
        if done is not None and mark in done:
            return False
        claimed = await db.claim_reminder(gym["id"], today, key)
        if done is not None:
            done.add(mark)  # только после ответа базы: если она недоступна — попробуем через минуту
        return claimed

    staff_due, client_due = set(), set()
    for group_id, settings in buckets:
        if reminder_due(now, settings) and await claim(_claim_key("last_reminder", group_id)):
            staff_due.add(group_id)
        # Спортсменам и родителям — каждый день во время напоминаний их группы
        if (gym["client_reminders"] and now.time() >= settings["reminder_time"]
                and await claim(_claim_key("client_reminder", group_id))):
            client_due.add(group_id)
    if staff_due:
        # Группы с одинаковым временем — одним сообщением
        log.info("Напоминание залу %s за %s, группы %s", gym["id"], today, staff_due)
        await send_gym_reminder(gym, today, staff_due)
    if client_due:
        await send_client_reminders(gym, today, client_due)
    # Подписка выключена (FREE_ATHLETES=0) — и проверять нечего
    if config.free_athletes > 0 and now.time() >= gym["reminder_time"] and await claim("plan_notice"):
        await send_plan_notice(gym, today)


# Расписание перечитывается из базы, когда его меняют в приложении (db.schedule_changed),
# и на всякий случай раз в несколько часов
SCHEDULE_REFRESH = timedelta(hours=6)


async def reminders_loop() -> None:
    """Раз в минуту проверяет, не пора ли какому-нибудь залу отправить напоминание.

    Расписание залов и групп хранится в памяти: база нужна, только когда напоминание действительно
    пора отправлять. Иначе бесплатная база Neon никогда бы не засыпала и за полмесяца исчерпала
    бы лимит часов работы. Отметка «сегодня уже отправлено» хранится в базе отдельно для каждого
    зала и группы: после перезапуска напоминание уйдёт в тот же день ровно один раз.
    """
    schedule: list[tuple] = []  # [(зал, [(group_id, настройки), …]), …]
    loaded_at: datetime | None = None
    done: set = set()
    while True:
        try:
            now = datetime.now(config.tz)
            if db.schedule_changed or loaded_at is None or now - loaded_at > SCHEDULE_REFRESH:
                db.schedule_changed = False  # до чтения: изменение во время чтения не потеряется
                schedule = [(gym, await reminder_buckets(gym)) for gym in await db.list_gyms()]
                loaded_at = now
                done = {d for d in done if d[2] == now.date()}  # вчерашние отметки не нужны
            for gym, buckets in schedule:
                try:
                    await check_gym_reminders(gym, now, buckets, done)
                except Exception:
                    # Ошибка в одном зале не должна мешать остальным
                    log.exception("Ошибка напоминания зала %s", gym["id"])
        except Exception:
            # Ошибка (например, база недоступна) не должна останавливать напоминания навсегда
            db.schedule_changed = True
            log.exception("Ошибка при отправке напоминаний")
        await asyncio.sleep(60)


# ---------- резервные копии ----------
async def send_backup(user_ids) -> None:
    """Копия всей базы файлом .json.gz. Восстановление: python backup.py restore <файл>."""
    raw = await backup.dump(db.pool)
    today = service.today()
    caption = (f"Резервная копия базы на {service.fmt_date(today)}: {backup.summary(raw)}.\n"
               "Храните файл — в нём личные данные спортсменов. Восстановление описано в DEPLOY.md.")
    for user_id in user_ids:
        try:
            await send_file(user_id, raw, f"backup_{today.isoformat()}.json.gz", caption)
        except TelegramAPIError as e:
            log.warning("Не удалось отправить копию %s: %s", user_id, e)


async def backup_loop() -> None:
    """Раз в день в BACKUP_TIME присылает копию базы владельцам бота. Между отправками база
    не трогается: цикл просто спит до нужного времени."""
    while True:
        now = datetime.now(config.tz)
        target = now.replace(hour=config.backup_time.hour, minute=config.backup_time.minute,
                             second=0, microsecond=0)
        if target <= now:
            # Время уже прошло: если сегодняшняя копия не ушла (сервис перезапускался) — отправим сейчас
            try:
                if await db.claim_reminder(0, now.date(), "backup"):
                    await send_backup(config.admin_ids)
            except Exception:
                log.exception("Не удалось сделать резервную копию")
            target += timedelta(days=1)
        await asyncio.sleep(max(60.0, (target - datetime.now(config.tz)).total_seconds()))


# ---------- оповещение владельцев бота об ошибках ----------
class AdminAlertHandler(logging.Handler):
    """Ошибки из логов — владельцам бота в Telegram, чтобы узнавать о сбоях не от клиентов.
    Не чаще раза в 10 минут; остальные только считаются."""

    INTERVAL = 600

    def __init__(self) -> None:
        super().__init__(logging.ERROR)
        self.last = float("-inf")
        self.skipped = 0

    def emit(self, record: logging.LogRecord) -> None:
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        now = monotonic_clock.monotonic()
        if now - self.last < self.INTERVAL:
            self.skipped += 1
            return
        self.last = now
        text = f"⚠️ Ошибка в боте: {record.getMessage()}"
        if record.exc_info and record.exc_info[1] is not None:
            text += f"\n{type(record.exc_info[1]).__name__}: {record.exc_info[1]}"
        if self.skipped:
            text += f"\n\nЕщё ошибок до этого: {self.skipped}."
            self.skipped = 0
        text += "\nПодробности — в логах Render."
        loop.create_task(notify_users(config.admin_ids, text[:3500]))


async def keep_alive_loop() -> None:
    """Не даёт бесплатному Render усыпить сервис: раз в KEEP_ALIVE_MINUTES минут заходит на свой
    публичный адрес. Запрос идёт через интернет, поэтому Render считает его входящим трафиком.
    Если адрес несколько раз подряд не отвечает — пишет владельцам бота."""
    url = f"{config.webapp_url}/health"
    failures, alerted = 0, False
    async with ClientSession(timeout=ClientTimeout(total=30)) as session:
        while True:
            await asyncio.sleep(config.keep_alive_minutes * 60)
            try:
                async with session.get(url) as resp:
                    ok = resp.status == 200
            except Exception as e:
                log.warning("Самопроверка %s не удалась: %s", url, e)
                ok = False
            if ok:
                if alerted:
                    await notify_users(config.admin_ids, "Бот снова доступен по своему адресу.")
                failures, alerted = 0, False
                continue
            failures += 1
            if failures == 3 and not alerted:
                alerted = True
                await notify_users(
                    config.admin_ids,
                    f"Бот не может достучаться до своего адреса {url} уже {failures} раза подряд. "
                    "Мини-приложение может не открываться — проверьте сервис в панели Render.",
                )


# ---------- запуск ----------
async def setup_bot_ui() -> None:
    await bot.set_my_commands([
        BotCommand(command="start", description="Открыть приложение"),
        BotCommand(command="remind", description="Кто должен оплатить"),
        BotCommand(command="stop", description="Отключить напоминания об оплате"),
        BotCommand(command="paysupport", description="Помощь по оплате подписки"),
        BotCommand(command="terms", description="Политика конфиденциальности"),
    ])
    if config.webapp_url:
        menu_button = MenuButtonWebApp(text="Оплаты", web_app=WebAppInfo(url=config.webapp_url))
    else:
        log.warning("WEBAPP_URL не задан — кнопка мини-приложения не будет показана")
        # Убираем старую кнопку, если она указывала на адрес, который больше не работает
        menu_button = MenuButtonDefault()
    # Без chat_id — кнопка по умолчанию для всех пользователей бота
    await bot.set_chat_menu_button(menu_button=menu_button)
    for admin_id in config.admin_ids:
        try:
            # Раньше кнопка ставилась только админам — переписываем их личную настройку
            await bot.set_chat_menu_button(chat_id=admin_id, menu_button=menu_button)
        except TelegramAPIError as e:
            log.warning("Не удалось поставить кнопку меню для %s: %s", admin_id, e)


WEBHOOK_PATH = "/tg/webhook"


def webhook_secret() -> str:
    # Telegram присылает его в заголовке каждого запроса: чужие запросы на webhook отбрасываются.
    # Выводим из токена, чтобы не заводить ещё одну переменную
    return hashlib.sha256(f"webhook:{config.token}".encode()).hexdigest()


async def main() -> None:
    log.info("Подключаюсь к базе…")
    await db.connect()
    await db.create_tables(
        legacy_admins=config.admin_ids,
        defaults=GymSettings(config.currency, config.reminder_time, tuple(sorted(config.reminder_days))),
        legacy_gym_name=config.legacy_gym_name,
    )
    dp.include_router(router)

    bot_info = await bot.get_me()
    app = create_app(db, on_gym_created=notify_gym_created, bot_username=bot_info.username, send_file=send_file,
                     create_invoice=create_invoice if config.free_athletes > 0 else None, notify=notify_users)
    if config.use_webhook:
        SimpleRequestHandler(dispatcher=dp, bot=bot, secret_token=webhook_secret()).register(
            app, path=WEBHOOK_PATH
        )

    runner = web.AppRunner(app)
    await runner.setup()
    await web.TCPSite(runner, config.web_host, config.web_port).start()
    log.info("Веб-сервер: http://%s:%s (публичный адрес: %s)",
             config.web_host, config.web_port, config.webapp_url or "не задан")

    await setup_bot_ui()
    if config.admin_ids:
        logging.getLogger().addHandler(AdminAlertHandler())
    reminders = asyncio.create_task(reminders_loop())
    backups = None
    if config.backup_time is not None and config.admin_ids:
        backups = asyncio.create_task(backup_loop())
    keep_alive = None
    if config.use_webhook and config.keep_alive_minutes > 0:
        keep_alive = asyncio.create_task(keep_alive_loop())
        log.info("Самопинг каждые %s мин: %s/health", config.keep_alive_minutes, config.webapp_url)
    try:
        if config.use_webhook:
            await bot.set_webhook(
                f"{config.webapp_url}{WEBHOOK_PATH}",
                secret_token=webhook_secret(),
                allowed_updates=dp.resolve_used_update_types(),
            )
            log.info("Режим webhook: %s%s", config.webapp_url, WEBHOOK_PATH)
            await asyncio.Event().wait()  # работаем, пока хостинг не остановит процесс
        else:
            # Если раньше стоял webhook (например, бот работал на Render), polling не получит сообщений
            await bot.delete_webhook()
            log.info("Режим polling")
            await dp.start_polling(bot)
    finally:
        reminders.cancel()
        if backups is not None:
            backups.cancel()
        if keep_alive is not None:
            keep_alive.cancel()
        await runner.cleanup()
        await db.disconnect()
        await bot.session.close()


if __name__ == "__main__":
    asyncio.run(main())
