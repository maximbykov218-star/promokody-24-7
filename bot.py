import asyncio
import logging
import os
import sqlite3
from datetime import datetime, date
from html import escape

from aiogram import Bot, Dispatcher, F
from aiogram.filters import Command, CommandStart
from aiogram.types import Message, InlineKeyboardMarkup, InlineKeyboardButton, CallbackQuery
from aiogram.utils.keyboard import InlineKeyboardBuilder
from dotenv import load_dotenv

load_dotenv()
TOKEN = os.getenv("BOT_TOKEN", "").strip()
ADMIN_IDS = {int(x) for x in os.getenv("ADMIN_IDS", "").split(",") if x.strip().isdigit()}
DB_PATH = os.getenv("DB_PATH", "promocodes.db")

if not TOKEN:
    raise RuntimeError("Укажите BOT_TOKEN в файле .env")

logging.basicConfig(level=logging.INFO)
bot = Bot(TOKEN)
dp = Dispatcher()

SHOPS = ["Ozon", "Wildberries", "Яндекс Маркет", "AliExpress", "Мегамаркет", "Другие"]

def db():
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn

def init_db():
    with db() as conn:
        conn.execute("""
        CREATE TABLE IF NOT EXISTS promos (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            shop TEXT NOT NULL,
            code TEXT NOT NULL,
            discount TEXT NOT NULL,
            description TEXT NOT NULL,
            url TEXT,
            expires TEXT,
            created_at TEXT NOT NULL,
            active INTEGER NOT NULL DEFAULT 1
        )""")
        conn.execute("""
        CREATE TABLE IF NOT EXISTS users (
            user_id INTEGER PRIMARY KEY,
            username TEXT,
            joined_at TEXT NOT NULL
        )""")

def save_user(user):
    with db() as conn:
        conn.execute(
            "INSERT OR REPLACE INTO users(user_id, username, joined_at) VALUES(?,?,COALESCE((SELECT joined_at FROM users WHERE user_id=?),?))",
            (user.id, user.username or "", user.id, datetime.utcnow().isoformat())
        )

def promo_is_current(row):
    if not row["expires"]:
        return True
    try:
        return date.fromisoformat(row["expires"]) >= date.today()
    except ValueError:
        return True

def get_promos(shop=None, limit=10):
    with db() as conn:
        if shop:
            rows = conn.execute(
                "SELECT * FROM promos WHERE active=1 AND shop=? ORDER BY id DESC LIMIT ?",
                (shop, limit)
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT * FROM promos WHERE active=1 ORDER BY id DESC LIMIT ?", (limit,)
            ).fetchall()
    return [r for r in rows if promo_is_current(r)]

def promo_text(p):
    expiry = f"\n⏳ Действует до: {escape(p['expires'])}" if p["expires"] else ""
    return (
        f"🏪 <b>{escape(p['shop'])}</b>\n"
        f"🎟 <b>Промокод: <code>{escape(p['code'])}</code></b>\n"
        f"💸 Скидка: {escape(p['discount'])}\n"
        f"ℹ️ {escape(p['description'])}{expiry}"
    )

def promo_keyboard(p):
    kb = InlineKeyboardBuilder()
    if p["url"]:
        kb.add(InlineKeyboardButton(text="Открыть магазин", url=p["url"]))
    kb.add(InlineKeyboardButton(text="Показать ещё", callback_data="latest"))
    return kb.as_markup()

def shop_keyboard():
    kb = InlineKeyboardBuilder()
    for shop in SHOPS:
        kb.button(text=shop, callback_data=f"shop:{shop}")
    kb.adjust(2)
    return kb.as_markup()

@dp.message(CommandStart())
async def start(message: Message):
    save_user(message.from_user)
    await message.answer(
        "👋 <b>Добро пожаловать в Промокоды 24/7!</b>\n\n"
        "Здесь собраны скидки и промокоды разных магазинов.\n"
        "Выберите магазин или используйте команды:\n"
        "/latest — последние предложения\n"
        "/shops — магазины\n"
        "/search слово — поиск по описанию\n\n"
        "Промокоды могут иметь ограничения. Перед покупкой проверьте условия на сайте магазина.",
        reply_markup=shop_keyboard()
    )

@dp.message(Command("shops"))
async def shops(message: Message):
    await message.answer("Выберите магазин:", reply_markup=shop_keyboard())

@dp.message(Command("latest"))
async def latest(message: Message):
    promos = get_promos(limit=10)
    if not promos:
        await message.answer("Пока нет опубликованных промокодов. Загляните позже!")
        return
    for p in promos:
        await message.answer(promo_text(p), reply_markup=promo_keyboard(p), parse_mode="HTML")

@dp.callback_query(F.data == "latest")
async def latest_callback(call: CallbackQuery):
    await call.answer()
    promos = get_promos(limit=5)
    if not promos:
        await call.message.answer("Пока нет опубликованных промокодов.")
        return
    for p in promos:
        await call.message.answer(promo_text(p), reply_markup=promo_keyboard(p), parse_mode="HTML")

@dp.callback_query(F.data.startswith("shop:"))
async def shop_callback(call: CallbackQuery):
    await call.answer()
    shop = call.data.split(":", 1)[1]
    promos = get_promos(shop=shop, limit=10)
    if not promos:
        await call.message.answer(f"Для магазина {escape(shop)} пока нет актуальных предложений.")
        return
    for p in promos:
        await call.message.answer(promo_text(p), reply_markup=promo_keyboard(p), parse_mode="HTML")

@dp.message(Command("search"))
async def search(message: Message):
    query = message.text.partition(" ")[2].strip()
    if not query:
        await message.answer("Напишите запрос: /search смартфон")
        return
    with db() as conn:
        rows = conn.execute(
            "SELECT * FROM promos WHERE active=1 AND (description LIKE ? OR shop LIKE ? OR discount LIKE ?) ORDER BY id DESC LIMIT 10",
            (f"%{query}%", f"%{query}%", f"%{query}%")
        ).fetchall()
    rows = [r for r in rows if promo_is_current(r)]
    if not rows:
        await message.answer("Ничего не найдено.")
        return
    for p in rows:
        await message.answer(promo_text(p), reply_markup=promo_keyboard(p), parse_mode="HTML")

@dp.message(Command("add"))
async def add_promo(message: Message):
    if message.from_user.id not in ADMIN_IDS:
        await message.answer("Эта команда доступна только администратору.")
        return
    raw = message.text.partition(" ")[2]
    parts = [x.strip() for x in raw.split("|")]
    if len(parts) != 6:
        await message.answer(
            "Формат команды:\n"
            "<code>/add Магазин | КОД | скидка | описание | ссылка | YYYY-MM-DD</code>\n"
            "Если срока нет, оставьте последнее поле пустым.",
            parse_mode="HTML"
        )
        return
    shop, code, discount, description, url, expires = parts
    if expires:
        try:
            date.fromisoformat(expires)
        except ValueError:
            await message.answer("Дата должна быть в формате YYYY-MM-DD.")
            return
    if url and not url.startswith(("https://", "http://")):
        await message.answer("Ссылка должна начинаться с https:// или http://")
        return
    with db() as conn:
        conn.execute(
            "INSERT INTO promos(shop,code,discount,description,url,expires,created_at) VALUES(?,?,?,?,?,?,?)",
            (shop, code, discount, description, url, expires or None, datetime.utcnow().isoformat())
        )
    await message.answer("✅ Промокод добавлен и опубликован в боте.")

@dp.message(Command("stats"))
async def stats(message: Message):
    if message.from_user.id not in ADMIN_IDS:
        await message.answer("Эта команда доступна только администратору.")
        return
    with db() as conn:
        users = conn.execute("SELECT COUNT(*) FROM users").fetchone()[0]
        promos = conn.execute("SELECT COUNT(*) FROM promos WHERE active=1").fetchone()[0]
    await message.answer(f"👥 Пользователей: {users}\n🎟 Активных записей: {promos}")

@dp.message()
async def fallback(message: Message):
    await message.answer("Не понял запрос. Нажмите /start, чтобы открыть меню.")

async def main():
    init_db()
    await dp.start_polling(bot)

if __name__ == "__main__":
    asyncio.run(main())