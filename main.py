"""Точка входа: Telegram-бот + веб-сервер мини-приложения + напоминания."""
import asyncio
import hashlib
import logging
from datetime import datetime

from aiogram import Bot, Dispatcher, F, Router
from aiogram.exceptions import TelegramAPIError
from aiogram.filters import Command, CommandStart
from aiogram.types import (
    BotCommand,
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


@router.message(CommandStart())
async def start(message: Message) -> None:
    if not config.webapp_url:
        await message.answer("WEBAPP_URL не задан в .env — мини-приложение недоступно.")
        return
    member = await db.get_membership(message.from_user.id)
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
    text = service.build_reminder_text(await db.list_athletes(member["id"]), service.today())
    await message.answer(text or "Все оплаты в порядке.", reply_markup=app_keyboard())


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
    text = service.build_reminder_text(await db.list_athletes(gym["id"]), today)
    if text is None:
        log.info("Зал %s: всё оплачено, напоминание не нужно", gym["id"])
        return
    for user_id in await db.staff_ids(gym["id"]):
        try:
            await bot.send_message(user_id, text, reply_markup=app_keyboard())
        except TelegramAPIError as e:
            # Например, сотрудник заблокировал бота — остальным всё равно отправляем
            log.warning("Не удалось отправить напоминание %s: %s", user_id, e)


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

    app = create_app(db, on_gym_created=notify_gym_created)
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
