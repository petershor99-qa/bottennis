from dotenv import load_dotenv

# .env загружаем ДО импорта модулей бота: database.py, start.py и admin.py
# читают DATABASE_URL / INVITE_CODE / ADMIN_ID на уровне модуля. Если load_dotenv()
# вызвать после импортов (как было), .env-only деплой получает дефолты:
# локальную БД, открытую регистрацию и выключенную админку.
load_dotenv()

import asyncio
import logging
import os

from aiogram import Bot, Dispatcher, F
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.exceptions import TelegramBadRequest, TelegramRetryAfter
from aiogram.filters import ExceptionTypeFilter
from aiogram.fsm.storage.memory import MemoryStorage, SimpleEventIsolation
from aiogram.types import ErrorEvent

from bot.db.database import async_session, init_db
from bot.handlers.admin import router as admin_router
from bot.handlers.challenge import router as challenge_router
from bot.handlers.history import router as history_router
from bot.handlers.leaderboard import router as leaderboard_router
from bot.handlers.match_result import router as match_result_router
from bot.handlers.notifications import router as notifications_router
from bot.handlers.photo import router as photo_router
from bot.handlers.profile import router as profile_router
from bot.handlers.start import router as start_router
from bot.handlers.year_vote import router as year_vote_router
from bot.middleware import DatabaseMiddleware, ReplyKeyboardMiddleware, UsageMiddleware
from bot.scheduler import setup_scheduler
from bot.webapp.config import webapp_base_url
from bot.webapp.menu_button import sync_menu_button
from bot.webapp.server import start_webapp

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(name)s | %(message)s",
)


async def on_telegram_bad_request(event: ErrorEvent) -> bool:
    """Обрабатывает ошибки Telegram, чтобы НИКОГДА не вешать спиннер на кнопке.

    Любой сбой рендера (двойной тап = "message is not modified", сломанный HTML
    и т.п.) без ответа на callback оставляет крутящийся спиннер на ~15 секунд,
    после чего Telegram отдаёт "query is too old". Поэтому на любой ошибке
    снимаем спиннер и логируем причину — бот остаётся отзывчивым."""
    msg = str(event.exception)
    callback = event.update.callback_query if event.update else None

    # Двойной тап по той же кнопке — штатная ситуация, гасим тихо.
    if "message is not modified" in msg:
        if callback:
            try:
                await callback.answer()
            except Exception:
                pass
        return True

    # Прочие ошибки (например сломанный HTML) — логируем с трейсом и снимаем спиннер.
    logging.error("Ошибка обработки апдейта: %s", msg, exc_info=event.exception)
    if callback:
        try:
            await callback.answer("Упс, что-то пошло не так. Попробуй ещё раз 🙏")
        except Exception:
            pass
    return True


async def on_telegram_rate_limit(event: ErrorEvent) -> bool:
    """RetryAfter (429) — Telegram rate-limit на редактирование сообщений.
    Снимаем спинер, пользователь может нажать кнопку ещё раз."""
    callback = event.update.callback_query if event.update else None
    if callback:
        try:
            await callback.answer()
        except Exception:
            pass
    return True


def _is_unexpected_error(event: ErrorEvent) -> bool:
    """Только исключения, не разобранные конкретными хендлерами выше
    (BadRequest/RetryAfter). Фильтр вместо порядка регистрации: в aiogram
    error-хендлеры вызываются от последнего зарегистрированного, и «голый»
    catch-all перехватил бы и тихий случай "message is not modified"."""
    return not isinstance(event.exception, (TelegramBadRequest, TelegramRetryAfter))


async def on_unexpected_error(event: ErrorEvent) -> bool:
    """Последняя страховка (v2.215.0): любое ДРУГОЕ исключение в хендлере —
    например, SQLite busy на коммите хвоста confirm_result — не должно
    оставлять крутящийся спинер на кнопке (~15 с до "query is too old").
    Лог с трейсбеком + ответ на callback тем же текстом, что у BadRequest."""
    logging.error("Необработанная ошибка апдейта", exc_info=event.exception)
    callback = event.update.callback_query if event.update else None
    if callback:
        try:
            await callback.answer("Упс, что-то пошло не так. Попробуй ещё раз 🙏")
        except Exception:
            pass
    return True


async def main() -> None:
    token = os.getenv("BOT_TOKEN")
    if not token:
        raise RuntimeError("BOT_TOKEN не задан в .env файле")

    # parse_mode="HTML" по умолчанию для всех сообщений — больше не нужно
    # указывать его в каждом вызове send_message/edit_text. Защищает от класса
    # багов «забыл parse_mode → сырые теги / сломанный рендер».
    bot = Bot(token=token, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
    # Правка счёта и подтверждение одного игрока не должны обгонять друг друга.
    dp = Dispatcher(storage=MemoryStorage(), events_isolation=SimpleEventIsolation())

    dp.update.middleware(DatabaseMiddleware(async_session))
    # Пассивный счётчик открытий экранов (этап 1 дорожной карты) — своя
    # сессия, отдельная от DatabaseMiddleware выше, см. bot/middleware.py.
    dp.callback_query.middleware(UsageMiddleware("callback"))
    dp.message.middleware(UsageMiddleware("command"))
    # Устаревшая постоянная клавиатура — один раз новая после действия игрока (v2.179.0)
    dp.callback_query.middleware(ReplyKeyboardMiddleware())
    dp.message.middleware(ReplyKeyboardMiddleware())

    dp.error.register(on_telegram_bad_request, ExceptionTypeFilter(TelegramBadRequest))
    dp.error.register(on_telegram_rate_limit, ExceptionTypeFilter(TelegramRetryAfter))
    dp.error.register(on_unexpected_error, _is_unexpected_error)

    # Бот работает только в личных чатах — в группах молчит
    dp.message.filter(F.chat.type == "private")
    dp.callback_query.filter(F.message.chat.type == "private")

    dp.include_router(admin_router)
    dp.include_router(start_router)
    dp.include_router(leaderboard_router)
    dp.include_router(profile_router)
    dp.include_router(history_router)
    dp.include_router(challenge_router)
    dp.include_router(photo_router)
    dp.include_router(match_result_router)
    dp.include_router(year_vote_router)
    dp.include_router(notifications_router)

    await init_db()

    scheduler = setup_scheduler(bot)
    scheduler.start()
    logging.info("Планировщик запущен.")

    # Mini App (v2.160.0): только чтение, в том же процессе. Без WEBAPP_URL в
    # .env не стартует. Сбой запуска (например, занят порт) не должен ронять
    # бота — приложение необязательно, бот работает как раньше.
    webapp_runner = None
    if webapp_base_url():
        try:
            webapp_runner = await start_webapp(token, async_session, bot, dp.storage)
        except Exception:
            logging.exception("Mini App не запустился, бот работает без него.")
    # Кнопка «Клуб» слева от строки ввода — по .env; без WEBAPP_URL возвращает
    # обычный список команд (откат без релиза).
    await sync_menu_button(bot)

    logging.info("Бот запущен. Нажми Ctrl+C для остановки.")
    try:
        await dp.start_polling(bot)
    finally:
        scheduler.shutdown()
        if webapp_runner is not None:
            await webapp_runner.cleanup()


if __name__ == "__main__":
    asyncio.run(main())
