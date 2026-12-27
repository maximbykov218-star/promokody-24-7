"""Public beta with owner-only catalog administration and no persisted visitor data."""
import asyncio
from contextlib import suppress
import logging
import hashlib
import os
import re
from datetime import date
from pathlib import Path
from collections import OrderedDict, deque
from time import monotonic
from html import escape
from urllib.parse import urlparse

from aiohttp import web
from aiogram import Bot, Dispatcher, F, BaseMiddleware
from aiogram.filters import Command, CommandStart
from aiogram.exceptions import TelegramAPIError
from aiogram.types import Message, CallbackQuery, InlineKeyboardButton, CopyTextButton, BotCommand, FSInputFile
from aiogram.utils.keyboard import InlineKeyboardBuilder
from aiogram.webhook.aiohttp_server import SimpleRequestHandler, setup_application
from dotenv import load_dotenv
from promo_db import PromoDB, today
from discovery import Discovery

SHOPS = ["Ozon", "Wildberries", "Яндекс Маркет", "AliExpress", "Мегамаркет", "Другие"]
WELCOME_IMAGE = Path(__file__).resolve().with_name("welcome.jpg")

def promo_text(p):
    expiry = f"\n⏳ Действует до: {escape(p['expires'])}" if p["expires"] else ""
    return (f"🏪 <b>{escape(p['shop'])}</b>\n"
            f"🎟 <b>Промокод: <code>{escape(p['code'])}</code></b>\n"
            f"💸 Скидка: {escape(p['discount'])}\n"
            f"ℹ️ {escape(p['description'])}{expiry}")

def promo_keyboard(p):
    kb = InlineKeyboardBuilder()
    kb.add(InlineKeyboardButton(text="📋 Скопировать код", copy_text=CopyTextButton(text=p["code"])))
    if p["url"]:
        kb.add(InlineKeyboardButton(text="Открыть магазин", url=p["url"]))
    kb.adjust(1)
    return kb.as_markup()

def shop_key(shop):
    return hashlib.sha256(shop.encode()).hexdigest()[:20]

def shop_keyboard(shops, page=0):
    kb = InlineKeyboardBuilder()
    size = 12
    page = max(0, min(page, (len(shops) - 1) // size))
    for shop in shops[page * size:(page + 1) * size]:
        kb.button(text=shop[:60], callback_data=f"shopid:{shop_key(shop)}")
    kb.adjust(2)
    nav = []
    if page > 0:
        nav.append(InlineKeyboardButton(text="◀️ Назад", callback_data=f"shops:{page-1}"))
    if (page + 1) * size < len(shops):
        nav.append(InlineKeyboardButton(text="Далее ▶️", callback_data=f"shops:{page+1}"))
    if nav:
        kb.row(*nav)
    kb.row(InlineKeyboardButton(text="🔥 Новые промокоды", callback_data="latest"))
    return kb.as_markup()

class AccessAndRateLimit(BaseMiddleware):
    """Only direct chats, public reads when enabled; bounded temporary rate counters."""
    def __init__(self, admins, public):
        self.admins = admins
        self.public = public
        self.recent = OrderedDict()

    async def __call__(self, handler, event, data):
        if isinstance(event, Message):
            if event.chat.type != "private" or not event.from_user:
                return None
        elif isinstance(event, CallbackQuery):
            if not isinstance(event.message, Message) or event.message.chat.type != "private":
                return None
        user_id = event.from_user.id
        if not self.public and user_id not in self.admins:
            return None
        if user_id not in self.admins:
            now = monotonic()
            while self.recent and (len(self.recent) >= 4096 or now-self.recent[next(iter(self.recent))][-1] > 30):
                self.recent.popitem(last=False)
            times = self.recent.pop(user_id, deque())
            while times and now-times[0] > 10:
                times.popleft()
            if len(times) >= 6:
                self.recent[user_id] = times
                if isinstance(event, CallbackQuery):
                    await event.answer("Слишком часто. Попробуй через несколько секунд.")
                return None
            times.append(now)
            self.recent[user_id] = times
        return await handler(event, data)

def make_dispatcher(db, admins, disposable=False, public=True, discovery=None):
    dp = Dispatcher()
    public = public and not disposable
    access = AccessAndRateLimit(admins, public)
    dp.message.outer_middleware(access)
    dp.callback_query.outer_middleware(access)

    async def catalog():
        custom = await asyncio.to_thread(db.shop_names)
        return list(dict.fromkeys(SHOPS + custom))

    def is_admin(message):
        return bool(message.from_user and message.from_user.id in admins and message.chat.type == "private")

    async def require_admin(message):
        if not is_admin(message):
            await message.answer("Эта команда доступна только владельцу.")
            return False
        return True

    async def show(message, promos, empty="Пока нет опубликованных промокодов."):
        if not promos:
            await message.answer(empty)
        for p in promos:
            await message.answer(promo_text(p), reply_markup=promo_keyboard(p), parse_mode="HTML")

    @dp.message(CommandStart())
    async def start(message: Message):
        text = ("🎁 <b>Промокоды 24/7</b>\n"
                + ("Открытая бета-версия. Бесплатно для всех.\n\n" if public else "Закрытая пробная версия.\n\n")
                + "Выбери магазин или команду:\n/latest — свежие предложения\n"
                  "/shops — каталог магазинов\n/search слово — поиск промокодов\n\n"
                  "Каталог пополняется вручную: публикуем только проверенные предложения. "
                  "Если кодов нет, загляни позже. Условия акции проверяй в магазине.")
        if is_admin(message):
            text += "\n\n🔐 <b>Меню владельца</b>\n/add — добавить код\n/remove — скрыть код\n/stats — статистика каталога\n/find — проверить источник\n/candidates — найденные коды"
            if disposable:
                text += "\n⚠️ Локальная демо-база может очиститься при перезапуске."
        try:
            if WELCOME_IMAGE.is_file():
                await message.answer_photo(FSInputFile(WELCOME_IMAGE))
        except (OSError, TelegramAPIError) as exc:
            # The normal text menu remains available if a photo cannot be uploaded.
            logging.getLogger(__name__).warning("Welcome image unavailable (%s)", type(exc).__name__)
        await message.answer(text, reply_markup=shop_keyboard(await catalog()), parse_mode="HTML")

    @dp.message(Command("shops"))
    async def shops(message: Message):
        await message.answer("Выбери магазин:", reply_markup=shop_keyboard(await catalog()))

    @dp.message(Command("latest"))
    async def latest(message: Message):
        await show(message, await asyncio.to_thread(db.get))

    @dp.callback_query(F.data == "latest")
    async def latest_callback(call: CallbackQuery):
        await call.answer()
        await show(call.message, await asyncio.to_thread(db.get, limit=5))

    @dp.callback_query(F.data.startswith("shops:"))
    async def shop_page(call: CallbackQuery):
        suffix = call.data.split(":", 1)[1]
        await call.answer()
        if suffix.isdigit() and len(suffix) <= 5:
            await call.message.edit_reply_markup(reply_markup=shop_keyboard(await catalog(), int(suffix)))

    @dp.callback_query(F.data.startswith("shopid:"))
    async def shop_by_id(call: CallbackQuery):
        await call.answer()
        key = call.data.split(":", 1)[1]
        shop = next((name for name in await catalog() if shop_key(name) == key), None)
        if shop is None:
            await call.message.answer("Магазин не найден. Открой /shops.")
            return
        await show(call.message, await asyncio.to_thread(db.get, shop=shop),
                   f"Для магазина {shop} пока нет актуальных предложений.")

    @dp.callback_query(F.data.startswith("shop:"))
    async def shop_callback(call: CallbackQuery):
        await call.answer()
        shop = call.data.split(":", 1)[1]
        await show(call.message, await asyncio.to_thread(db.get, shop=shop),
                   f"Для магазина {shop} пока нет актуальных предложений.")

    @dp.message(Command("search"))
    async def search(message: Message):
        query = message.text.partition(" ")[2].strip()
        if not query or len(query) > 100:
            await message.answer("Напиши короткий запрос (до 100 символов): /search смартфон")
            return
        await show(message, await asyncio.to_thread(db.get, query=query), "Ничего не найдено.")

    @dp.message(Command("add"))
    async def add(message: Message):
        if not await require_admin(message):
            return
        parts = [x.strip() for x in message.text.partition(" ")[2].split("|")]
        if len(parts) != 6:
            await message.answer("Формат:\n/add Магазин | КОД | скидка | условия | ссылка | YYYY-MM-DD\n"
                                 "Добавляй только проверенные предложения. Если срока нет, оставь последнее поле пустым.")
            return
        shop, code, discount, description, url, expires = parts
        if not all((shop, code, discount, description)) or any(len(v) > 500 for v in parts) or len(code) > 64:
            await message.answer("Заполни магазин, код, скидку и условия (код до 64 символов).")
            return
        if expires:
            try:
                if date.fromisoformat(expires).isoformat() != expires or expires < today():
                    raise ValueError
            except ValueError:
                await message.answer("Укажи будущую или сегодняшнюю дату в формате YYYY-MM-DD.")
                return
        if url:
            try:
                p = urlparse(url)
                valid = p.scheme in ("http", "https") and p.hostname and not p.username and not p.password
            except ValueError:
                valid = False
            if not valid:
                await message.answer("Нужна обычная ссылка http:// или https://.")
                return
        await asyncio.to_thread(db.add, shop, code, discount, description, url, expires)
        await message.answer("✅ Код сохранён в каталоге. Проверка действительности — вручную.")

    @dp.message(Command("remove"))
    async def remove(message: Message):
        if not await require_admin(message):
            return
        parts = [v.strip() for v in message.text.partition(" ")[2].split("|")]
        if len(parts) != 2 or not all(parts):
            await message.answer("Формат: /remove Магазин | КОД")
            return
        found = await asyncio.to_thread(db.deactivate, *parts)
        await message.answer("Код скрыт." if found else "Активный код не найден.")

    async def show_candidates(message, offset=0):
        rows = await asyncio.to_thread(db.candidates, 5, offset)
        if not rows:
            await message.answer("В списке на проверку пока нет актуальных кандидатов.")
            return
        checked = await asyncio.to_thread(db.candidates_last_sync)
        lines = ["🔎 <b>Кандидаты из Admitad (не опубликованы)</b>" +
                 (f"\nПоследняя загрузка: {escape(checked)}" if checked else "")]
        for p in rows:
            line = (f"\n🏪 {escape(p['shop'])} — <code>{escape(p['code'])}</code>"
                    f"\n{escape(p['discount'])} • до {escape(p['expires_at'][:10])} (UTC)"
                    f"\n{escape(p['description'])}")
            if p["url"]:
                line += f"\nОфициальный сайт: {escape(p['url'])}"
            lines.append(line)
        # Send as separate messages to avoid Telegram length limit.
        await message.answer(lines[0], parse_mode="HTML")
        for line in lines[1:]:
            await message.answer(line, parse_mode="HTML")
        await message.answer("Это данные источника, не проверка покупки. Перед /add проверь условия и разрешение размещения. Следующие 5: /candidates " + str(offset+5))

    @dp.message(Command("find"))
    async def find(message: Message):
        if not await require_admin(message):
            return
        if discovery is None or not discovery.configured:
            await message.answer("Источник пока не подключён. Нужна CSV-выгрузка Admitad для вашей площадки.")
            return
        await message.answer("Ищу новые промокоды в разрешённой выгрузке.")
        result = await discovery.refresh(force=True)
        await message.answer(result)
        await show_candidates(message)

    @dp.message(Command("candidates"))
    async def candidates(message: Message):
        if not await require_admin(message):
            return
        offset_text = message.text.partition(" ")[2].strip()
        if offset_text and (not offset_text.isdigit() or len(offset_text)>5):
            await message.answer("Формат: /candidates или /candidates 5")
            return
        await show_candidates(message, offset=int(offset_text or 0))

    @dp.message(Command("stats"))
    async def stats(message: Message):
        if not await require_admin(message):
            return
        await message.answer(f"🎟 Активных промокодов: {await asyncio.to_thread(db.count)}\n"
                             "Личные данные пользователей не сохраняются.")

    @dp.message()
    async def fallback(message: Message):
        await message.answer("Нажми /start, чтобы открыть меню.")
    return dp

def make_app(bot, dp, db, secret, public_url=None, discovery=None):
    if not re.fullmatch(r"[A-Za-z0-9_-]{20,256}", secret):
        raise ValueError("WEBHOOK_SECRET must be 20–256 letters, digits, hyphens or underscores")
    app = web.Application(client_max_size=1024**2)

    async def health(_request):
        return web.json_response({"status": "ok"})

    worker = None
    async def startup(bot: Bot):
        nonlocal worker
        await asyncio.to_thread(db.init)
        await asyncio.to_thread(db.init_discovery)
        # Registration is explicit at actual service launch, not during local tests.
        if public_url:
            await bot.set_webhook(public_url.rstrip("/") + "/telegram",
                                  secret_token=secret,
                                  allowed_updates=dp.resolve_used_update_types())
            profile = await bot.get_me()
            if profile.username:
                print(f"Telegram bot ready: https://t.me/{profile.username}", flush=True)
            try:
                await bot.set_my_commands([
                    BotCommand(command="start", description="Главное меню"),
                    BotCommand(command="shops", description="Магазины"),
                    BotCommand(command="latest", description="Свежие промокоды"),
                    BotCommand(command="search", description="Поиск по каталогу"),
                ])
            except Exception:
                logging.warning("Не удалось обновить список команд Telegram.")
        if discovery and discovery.configured:
            worker = asyncio.create_task(discovery.run())

    async def stop_worker():
        if worker:
            worker.cancel()
            with suppress(asyncio.CancelledError):
                await worker

    dp.startup.register(startup)
    dp.shutdown.register(stop_worker)
    app.router.add_get("/healthz", health)
    app.router.add_get("/", health)
    SimpleRequestHandler(dispatcher=dp, bot=bot, secret_token=secret,
                         handle_in_background=False).register(app, path="/telegram")
    setup_application(app, dp, bot=bot)
    return app

def main():
    load_dotenv()
    logging.basicConfig(level=logging.WARNING)
    token = os.environ.get("BOT_TOKEN", "").strip()
    admins = {int(x.strip()) for x in os.environ.get("ADMIN_IDS", "").split(",") if x.strip().isdigit()}
    raw_secret = os.environ.get("WEBHOOK_SECRET", "").strip()
    if len(raw_secret) < 20:
        raise RuntimeError("Set a random WEBHOOK_SECRET of at least 20 characters.")
    # Render generates base64, which may contain characters Telegram rejects.
    # Derive a stable Telegram-compatible header value without exposing the secret.
    secret = hashlib.sha256(raw_secret.encode()).hexdigest()
    public_url = os.environ.get("PUBLIC_URL", "").strip() or os.environ.get("RENDER_EXTERNAL_URL", "").strip()
    url = os.environ.get("DATABASE_URL", "").strip()
    disposable = os.environ.get("DISPOSABLE_DEMO", "") == "1"
    if not token or not admins or not public_url.startswith("https://"):
        raise RuntimeError("Set BOT_TOKEN, ADMIN_IDS and HTTPS PUBLIC_URL (or RENDER_EXTERNAL_URL).")
    if not url and not disposable:
        raise RuntimeError("Set DATABASE_URL for durable data, or explicitly set DISPOSABLE_DEMO=1.")
    db = PromoDB(url, os.environ.get("DB_PATH", "trial-promos.db"))
    bot = Bot(token)
    discovery = Discovery(db, os.getenv("ADMITAD_FEED_URL", ""))
    dp = make_dispatcher(db, admins, disposable=not bool(url), public=os.getenv("PUBLIC_MODE", "1") != "0", discovery=discovery)
    web.run_app(make_app(bot, dp, db, secret, public_url, discovery), host="0.0.0.0",
                port=int(os.environ.get("PORT", "10000")))

if __name__ == "__main__":
    main()
