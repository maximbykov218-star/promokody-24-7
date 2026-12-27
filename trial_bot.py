"""Private webhook trial. Original bot.py and its database remain untouched."""
import asyncio
import logging
import hashlib
import os
import re
from datetime import date
from html import escape
from urllib.parse import urlparse

from aiohttp import web
from aiogram import Bot, Dispatcher, F, BaseMiddleware
from aiogram.filters import Command, CommandStart
from aiogram.types import Message, CallbackQuery, InlineKeyboardButton
from aiogram.utils.keyboard import InlineKeyboardBuilder
from aiogram.webhook.aiohttp_server import SimpleRequestHandler, setup_application
from dotenv import load_dotenv
from promo_db import PromoDB, today

SHOPS = ["Ozon", "Wildberries", "Яндекс Маркет", "AliExpress", "Мегамаркет", "Другие"]

def promo_text(p):
    expiry = f"\n⏳ Действует до: {escape(p['expires'])}" if p["expires"] else ""
    return (f"🏪 <b>{escape(p['shop'])}</b>\n"
            f"🎟 <b>Промокод: <code>{escape(p['code'])}</code></b>\n"
            f"💸 Скидка: {escape(p['discount'])}\n"
            f"ℹ️ {escape(p['description'])}{expiry}")

def promo_keyboard(p):
    kb = InlineKeyboardBuilder()
    if p["url"]:
        kb.add(InlineKeyboardButton(text="Открыть магазин", url=p["url"]))
    return kb.as_markup() if p["url"] else None

def shop_keyboard():
    kb = InlineKeyboardBuilder()
    for shop in SHOPS:
        kb.button(text=shop, callback_data=f"shop:{shop}")
    kb.adjust(2)
    return kb.as_markup()

class PrivateOnly(BaseMiddleware):
    def __init__(self, admins):
        self.admins = admins

    async def __call__(self, handler, event, data):
        if isinstance(event, Message):
            if event.chat.type != "private" or not event.from_user or event.from_user.id not in self.admins:
                return None
        elif isinstance(event, CallbackQuery):
            if not isinstance(event.message, Message) or event.message.chat.type != "private" or event.from_user.id not in self.admins:
                return None
        return await handler(event, data)

def make_dispatcher(db, admins, disposable=False):
    dp = Dispatcher()
    dp.message.outer_middleware(PrivateOnly(admins))
    dp.callback_query.outer_middleware(PrivateOnly(admins))

    async def show(message, promos, empty="Пока нет опубликованных промокодов."):
        if not promos:
            await message.answer(empty)
        for p in promos:
            await message.answer(promo_text(p), reply_markup=promo_keyboard(p), parse_mode="HTML")

    @dp.message(CommandStart())
    async def start(message: Message):
        await message.answer(
            "👋 <b>Промокоды 24/7</b>\nЗакрытая пробная версия.\n\n"
            "Выбери магазин или команду:\n/latest — актуальные предложения\n"
            "/shops — магазины\n/search слово — поиск\n"
            "/add — добавить проверенный код\n/remove — скрыть код\n/stats — статистика каталога"
            "\n\nПробный каталог не заполняется вымышленными кодами."
            + ("\n⚠️ Локальная демо-база: записи могут исчезнуть при перезапуске." if disposable else ""),
            reply_markup=shop_keyboard(), parse_mode="HTML")

    @dp.message(Command("shops"))
    async def shops(message: Message):
        await message.answer("Выбери магазин:", reply_markup=shop_keyboard())

    @dp.message(Command("latest"))
    async def latest(message: Message):
        await show(message, await asyncio.to_thread(db.get))

    @dp.callback_query(F.data == "latest")
    async def latest_callback(call: CallbackQuery):
        await call.answer()
        await show(call.message, await asyncio.to_thread(db.get, limit=5))

    @dp.callback_query(F.data.startswith("shop:"))
    async def shop_callback(call: CallbackQuery):
        await call.answer()
        shop = call.data.split(":", 1)[1]
        await show(call.message, await asyncio.to_thread(db.get, shop=shop),
                   f"Для магазина {shop} пока нет актуальных предложений.")

    @dp.message(Command("search"))
    async def search(message: Message):
        query = message.text.partition(" ")[2].strip()
        if not query:
            await message.answer("Напиши запрос: /search смартфон")
            return
        await show(message, await asyncio.to_thread(db.get, query=query), "Ничего не найдено.")

    @dp.message(Command("add"))
    async def add(message: Message):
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
        await message.answer("✅ Код сохранён в пробном каталоге. Проверка действительности — вручную.")

    @dp.message(Command("remove"))
    async def remove(message: Message):
        parts = [v.strip() for v in message.text.partition(" ")[2].split("|")]
        if len(parts) != 2 or not all(parts):
            await message.answer("Формат: /remove Магазин | КОД")
            return
        found = await asyncio.to_thread(db.deactivate, *parts)
        await message.answer("Код скрыт." if found else "Активный код не найден.")

    @dp.message(Command("stats"))
    async def stats(message: Message):
        await message.answer(f"🎟 Активных промокодов: {await asyncio.to_thread(db.count)}\n"
                             "Личные данные пользователей не сохраняются.")

    @dp.message()
    async def fallback(message: Message):
        await message.answer("Нажми /start, чтобы открыть меню.")
    return dp

def make_app(bot, dp, db, secret, public_url=None):
    if not re.fullmatch(r"[A-Za-z0-9_-]{20,256}", secret):
        raise ValueError("WEBHOOK_SECRET must be 20–256 letters, digits, hyphens or underscores")
    app = web.Application(client_max_size=1024**2)

    async def health(_request):
        return web.json_response({"status": "ok"})

    async def startup(bot: Bot):
        await asyncio.to_thread(db.init)
        # Registration is explicit at actual service launch, not during local tests.
        if public_url:
            await bot.set_webhook(public_url.rstrip("/") + "/telegram",
                                  secret_token=secret,
                                  allowed_updates=dp.resolve_used_update_types())
    dp.startup.register(startup)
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
    dp = make_dispatcher(db, admins, disposable=not bool(url))
    web.run_app(make_app(bot, dp, db, secret, public_url), host="0.0.0.0",
                port=int(os.environ.get("PORT", "10000")))

if __name__ == "__main__":
    main()
