"""Точка входа: Telegram-бот + веб-сервер мини-приложения + напоминания."""
import asyncio
import hashlib
import logging
from datetime import datetime

from aiogram import Bot, Dispatcher, F, Router
from aiogram.exceptions import TelegramAPIError
from aiogram.filters import Command, CommandObject, CommandStart
from aiogram.types import (
    BotCommand,
    BufferedInputFile,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    MenuButtonDefault,
    MenuButtonWebApp,
    Message,
    WebAppInfo,
)
from aiogram.webhook.aiohttp_server import SimpleRequestHandler
from aiohttp import web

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
        await message.answer(
            f"Вы уже работаете в зале «{data['gym_name']}». "
            "Чтобы перейти в другой зал, попросите владельца удалить вас из текущего.",
            reply_markup=app_keyboard(),
        )
        return
    if status == "invalid":
        await message.answer(
            "Ссылка-приглашение недействительна: она уже использована, отозвана или истекла (действует 7 дней). "
            "Попросите владельца зала прислать новую."
        )
        return
    role = service.ROLE_NAMES[data["role"]]
    await message.answer(
        f"Готово! Вы — {role} в зале «{data['gym_name']}».\nОткройте приложение:",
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
        elif st.code == "used":
            text = "занятия по абонементу закончились"
        else:
            text = f"оплачено до {service.fmt_date(st.paid_until)}"
        if st.visits_left is not None and st.code in ("ok", "soon"):
            text += f", осталось занятий: {st.visits_left}"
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
        await message.answer(
            f"Учёт оплат зала «{member['name']}».\nВсё делается в приложении:",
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
        await message.answer(
            "Регистрация новых залов пока закрыта. Напишите владельцу бота.\n"
            f"Ваш Telegram ID: {message.from_user.id}"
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
def reminder_due(now: datetime, gym) -> bool:
    """Сегодня у зала день напоминаний и время уже наступило."""
    return now.weekday() in gym["reminder_days"] and now.time() >= gym["reminder_time"]


async def send_gym_reminder(gym, today) -> None:
    athletes = await db.list_athletes(gym["id"])
    for member in await db.list_staff(gym["id"]):
        # Каждому — свой список: тренеру только его группы
        text = service.build_reminder_text(visible_athletes(athletes, member["role"], member["group_ids"]), today)
        if text is None:
            continue
        try:
            await bot.send_message(member["user_id"], text, reply_markup=app_keyboard())
        except TelegramAPIError as e:
            # Например, сотрудник заблокировал бота — остальным всё равно отправляем
            log.warning("Не удалось отправить напоминание %s: %s", member["user_id"], e)


async def send_client_reminders(gym, today) -> None:
    """Напоминания спортсменам и родителям: каждое — один раз за период."""
    subscribers = await db.clients_by_athlete(gym["id"])
    if not subscribers:
        return
    for a in await db.list_athletes(gym["id"]):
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


async def send_file(user_id: int, data: bytes, filename: str, caption: str) -> None:
    await bot.send_document(user_id, BufferedInputFile(data, filename=filename), caption=caption)


async def reminders_loop() -> None:
    """Раз в минуту проверяет, не пора ли какому-нибудь залу отправить напоминание.

    Отметка «сегодня уже отправлено» хранится в базе отдельно для каждого зала: если сервис
    спал или перезапускался, напоминание уйдёт при первом пробуждении в тот же день, ровно один раз.
    """
    while True:
        try:
            now = datetime.now(config.tz)
            for gym in await db.list_gyms():
                try:
                    if reminder_due(now, gym) and await db.claim_reminder(gym["id"], now.date()):
                        log.info("Напоминание залу %s за %s", gym["id"], now.date())
                        await send_gym_reminder(gym, now.date())
                    # Спортсменам и родителям — каждый день в то же время
                    if (gym["client_reminders"] and now.time() >= gym["reminder_time"]
                            and await db.claim_reminder(gym["id"], now.date(), "client_reminder")):
                        await send_client_reminders(gym, now.date())
                except Exception:
                    # Ошибка в одном зале не должна мешать остальным
                    log.exception("Ошибка напоминания зала %s", gym["id"])
        except Exception:
            # Ошибка (например, база недоступна) не должна останавливать напоминания навсегда
            log.exception("Ошибка при отправке напоминаний")
        await asyncio.sleep(60)


# ---------- запуск ----------
async def setup_bot_ui() -> None:
    await bot.set_my_commands([
        BotCommand(command="start", description="Открыть приложение"),
        BotCommand(command="remind", description="Кто должен оплатить"),
        BotCommand(command="stop", description="Отключить напоминания об оплате"),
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
    app = create_app(db, on_gym_created=notify_gym_created, bot_username=bot_info.username, send_file=send_file)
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
    reminders = asyncio.create_task(reminders_loop())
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
        await runner.cleanup()
        await db.disconnect()
        await bot.session.close()


if __name__ == "__main__":
    asyncio.run(main())
