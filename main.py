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
from db import Database

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
log = logging.getLogger("bot")

bot = Bot(token=config.token)
dp = Dispatcher()
db = Database(**config.db_params)

admin_router = Router(name="admin")
admin_router.message.filter(F.from_user.id.in_(config.admin_ids))


def app_keyboard() -> InlineKeyboardMarkup | None:
    if not config.webapp_url:
        return None
    return InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="📱 Открыть оплаты", web_app=WebAppInfo(url=config.webapp_url))
    ]])


@admin_router.message(CommandStart())
async def start(message: Message) -> None:
    if not config.webapp_url:
        await message.answer("⚠️ WEBAPP_URL не задан в .env — мини-приложение недоступно.")
        return
    await message.answer(
        "Здравствуйте! Учёт оплат вечерней группы Кунг-Фу.\n"
        "Все действия — в мини-приложении 👇",
        reply_markup=app_keyboard(),
    )


@admin_router.message(Command("remind"))
async def remind_now(message: Message) -> None:
    text = service.build_reminder_text(await db.list_athletes(), service.today())
    await message.answer(text or "✅ Все оплаты в порядке!", reply_markup=app_keyboard())


guest_router = Router(name="guest")


@guest_router.message()
async def no_access(message: Message) -> None:
    # Роутер подключён после admin_router: сюда попадает всё, что тот не обработал
    await message.answer(
        f"⛔ Этот бот только для администратора.\nВаш Telegram ID: {message.from_user.id}"
    )


# ---------- напоминания ----------
def reminder_due(now: datetime) -> bool:
    """Сегодня день напоминаний и время уже наступило."""
    return now.weekday() in config.reminder_days and now.time() >= config.reminder_time


async def send_reminders() -> None:
    text = service.build_reminder_text(await db.list_athletes(), service.today())
    if text is None:
        log.info("Напоминание: всё оплачено, сообщение не отправлено")
        return
    for admin_id in config.admin_ids:
        try:
            await bot.send_message(admin_id, text, reply_markup=app_keyboard())
        except TelegramAPIError:
            log.exception("Не удалось отправить напоминание %s", admin_id)


async def reminders_loop() -> None:
    """Раз в минуту проверяет, не пора ли отправить напоминание.

    Отметка «сегодня уже отправлено» хранится в базе: если сервис спал или перезапускался
    в 18:00, напоминание уйдёт при первом пробуждении в тот же день, и ровно один раз.
    """
    log.info("Напоминания: %s, дни %s (0=пн)", config.reminder_time.strftime("%H:%M"),
             ",".join(map(str, sorted(config.reminder_days))))
    while True:
        try:
            now = datetime.now(config.tz)
            if reminder_due(now) and await db.claim_reminder(now.date()):
                log.info("Отправляю напоминание за %s", now.date())
                await send_reminders()
        except Exception:
            # Ошибка (например, база недоступна) не должна останавливать напоминания навсегда
            log.exception("Ошибка при отправке напоминаний")
        await asyncio.sleep(60)


# ---------- запуск ----------
async def setup_bot_ui() -> None:
    await bot.set_my_commands([
        BotCommand(command="start", description="Открыть мини-приложение"),
        BotCommand(command="remind", description="Кто должен оплатить"),
    ])
    if config.webapp_url:
        menu_button = MenuButtonWebApp(text="Оплаты", web_app=WebAppInfo(url=config.webapp_url))
    else:
        log.warning("WEBAPP_URL не задан — кнопка мини-приложения не будет показана")
        # Убираем старую кнопку, если она указывала на адрес, который больше не работает
        menu_button = MenuButtonDefault()
    for admin_id in config.admin_ids:
        try:
            await bot.set_chat_menu_button(chat_id=admin_id, menu_button=menu_button)
        except TelegramAPIError as e:
            # Например, админ ещё ни разу не писал боту
            log.warning("Не удалось поставить кнопку меню для %s: %s", admin_id, e)


WEBHOOK_PATH = "/tg/webhook"


def webhook_secret() -> str:
    # Telegram присылает его в заголовке каждого запроса: чужие запросы на webhook отбрасываются.
    # Выводим из токена, чтобы не заводить ещё одну переменную
    return hashlib.sha256(f"webhook:{config.token}".encode()).hexdigest()


async def main() -> None:
    log.info("Подключаюсь к базе…")
    await db.connect()
    await db.create_tables()
    dp.include_routers(admin_router, guest_router)

    app = create_app(db)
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
