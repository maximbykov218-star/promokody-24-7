"""Public beta with owner-only catalog administration and no persisted visitor data."""
import asyncio
from contextlib import suppress
import logging
import hashlib
import os
import re
from datetime import date
from decimal import Decimal
from pathlib import Path
from zipfile import BadZipFile
from collections import OrderedDict, deque
from time import monotonic
from html import escape
from urllib.parse import urlparse

from aiohttp import web
from aiogram import Bot, Dispatcher, F, BaseMiddleware
from aiogram.filters import Command, CommandStart
from aiogram.exceptions import (TelegramAPIError, TelegramBadRequest, TelegramNetworkError,
                                 TelegramRetryAfter, TelegramUnauthorizedError, TelegramForbiddenError)
from aiogram.types import Message, CallbackQuery, InlineKeyboardButton, CopyTextButton, BotCommand, FSInputFile, BufferedInputFile
from aiogram.utils.keyboard import InlineKeyboardBuilder
from aiogram.webhook.aiohttp_server import SimpleRequestHandler, setup_application
from dotenv import load_dotenv
from promo_db import PromoDB, today
from discovery import Discovery
from shop_catalog import ShopCatalog, CATEGORY_LABELS, normalize, allowed_shop, resolve_shop
from subscriptions import NotificationService, production_store, now_us
from shop_visuals import icon, header_image
from audience import Audience

WELCOME_IMAGE = Path(__file__).resolve().with_name("welcome.jpg")
DIAGNOSTICS = logging.getLogger("promo.diagnostics")


def error_category(exc):
    """Fixed vocabulary: never emit exception text, URLs, request data or identifiers."""
    # SQLSTATE is a standard code, not server-provided error prose.
    sqlstate = getattr(exc, "sqlstate", None)
    if sqlstate == "55P03":
        return "database_lock_timeout"
    if sqlstate == "57014":
        return "database_statement_timeout"
    if isinstance(sqlstate, str) and sqlstate.startswith("08"):
        return "database_connection"
    if isinstance(exc, (TimeoutError, asyncio.TimeoutError)):
        return "timeout"
    if isinstance(exc, TelegramUnauthorizedError):
        return "telegram_unauthorized"
    if isinstance(exc, TelegramForbiddenError):
        return "telegram_forbidden"
    if isinstance(exc, TelegramRetryAfter):
        return "telegram_rate_limit"
    if isinstance(exc, TelegramNetworkError):
        return "telegram_network"
    if isinstance(exc, TelegramAPIError):
        return "telegram_api"
    return "other"


def webhook_error_category(message):
    """Convert arbitrary Telegram server prose to a small non-sensitive category."""
    if not message:
        return "none"
    value = str(message).casefold()
    if "401" in value or "unauthorized" in value:
        return "http_401"
    if "403" in value or "forbidden" in value:
        return "http_403"
    if "404" in value or "not found" in value:
        return "http_404"
    if "429" in value or "too many requests" in value:
        return "http_429"
    if any(item in value for item in ("500", "502", "503", "504", "bad gateway", "service unavailable")):
        return "http_5xx"
    if "timeout" in value or "timed out" in value:
        return "timeout"
    if "ssl" in value or "certificate" in value or "tls" in value:
        return "tls"
    if "connection" in value or "resolve" in value:
        return "connection"
    return "other"


async def report_webhook_info(bot, expected_url, expected_updates):
    """Read-only startup check; an unavailable diagnostic never stops the app."""
    try:
        info = await asyncio.wait_for(bot.get_webhook_info(request_timeout=5), timeout=6)
        state = "expected" if info.url == expected_url else ("missing" if not info.url else "other")
        updates = set(info.allowed_updates or [])
        DIAGNOSTICS.info("webhook_info endpoint=%s pending=%d allowed_updates_match=%s last_error=%s",
                         state, info.pending_update_count, updates == set(expected_updates),
                         webhook_error_category(info.last_error_message))
    except Exception as exc:
        DIAGNOSTICS.warning("webhook_info_unavailable category=%s", error_category(exc))


@web.middleware
async def log_webhook(request, handler):
    # No user IDs, update contents, headers, query strings, source addresses or raw errors.
    if request.path != "/telegram":
        return await handler(request)
    started = monotonic()
    DIAGNOSTICS.info("webhook_request_received")
    try:
        response = await handler(request)
    except web.HTTPException as exc:
        DIAGNOSTICS.info("webhook_request_finished status=%d duration_ms=%d", exc.status,
                         int((monotonic() - started) * 1000))
        raise
    except Exception as exc:
        DIAGNOSTICS.warning("webhook_request_failed category=%s duration_ms=%d", error_category(exc),
                            int((monotonic() - started) * 1000))
        # Preserve a retryable failure for Telegram. No early ACK or queue dropping.
        return web.Response(status=500, text="Webhook processing failed")
    DIAGNOSTICS.info("webhook_request_finished status=%d duration_ms=%d", response.status,
                     int((monotonic() - started) * 1000))
    return response

def rubles(value):
    return f"{value:,.2f}".replace(",", " ").replace(".", ",") + " ₽"

def price_example(product, before_text, after_text, checked_text, source):
    """Format an owner's verified, product-specific calculation without changing storage."""
    if not product.strip() or len(product) > 160:
        raise ValueError("Укажи название конкретного товара (до 160 символов).")
    # Reject exponents, non-finite numbers, negative values and sub-kopeck amounts.
    pattern = r"[0-9]{1,10}(?:[.,][0-9]{1,2})?"
    if not re.fullmatch(pattern, before_text) or not re.fullmatch(pattern, after_text):
        raise ValueError("Цены укажи обычными числами в рублях, не более двух знаков после запятой.")
    before = Decimal(before_text.replace(",", "."))
    after = Decimal(after_text.replace(",", "."))
    if before <= 0 or after < 0 or after > before:
        raise ValueError("Цена без кода должна быть больше нуля; цена с кодом — от нуля до исходной.")
    try:
        checked = date.fromisoformat(checked_text)
        if checked.isoformat() != checked_text or checked_text > today():
            raise ValueError
    except ValueError:
        raise ValueError("Укажи дату проверки цены YYYY-MM-DD, не позднее сегодняшней.") from None
    try:
        parsed = urlparse(source)
        valid_source = (parsed.scheme == "https" and parsed.hostname and "." in parsed.hostname
                        and not parsed.username and not parsed.password
                        and not any(ch.isspace() for ch in source))
    except ValueError:
        valid_source = False
    if not valid_source:
        raise ValueError("Нужна публичная HTTPS-ссылка на конкретный товар или источник его цены.")
    return (
        f"Пример расчёта на {checked.strftime('%d.%m.%Y')}\n"
        f"Товар: {product}\n"
        f"Цена без кода: {rubles(before)}\n"
        f"Цена с кодом (расчётно): {rubles(after)}\n"
        f"Экономия: {rubles(before-after)}\n"
        f"Источник цены: {source}\n"
        "Цена может измениться. Фактическое списание проверь в корзине."
    )

def promo_text(p):
    expiry = f"\n⏳ Действует до: {escape(p['expires'])}" if p["expires"] else ""
    return (f"🏪 <b>{escape(p['shop'])}</b>\n"
            f"🎟 <b>Промокод: <code>{escape(p['code'])}</code></b>\n"
            f"💸 Скидка: {escape(p['discount'])}\n"
            f"ℹ️ {escape(p['description'])}{expiry}")

def promo_keyboard(p, back=False):
    kb = InlineKeyboardBuilder()
    kb.add(InlineKeyboardButton(text="📋 Скопировать код", copy_text=CopyTextButton(text=p["code"])))
    if p["url"]:
        kb.add(InlineKeyboardButton(text="Открыть магазин", url=p["url"]))
    if back:
        kb.add(InlineKeyboardButton(text="◀️ Каталог магазинов", callback_data="catalog:home"))
    kb.adjust(1)
    return kb.as_markup()

def shop_key(shop):
    return hashlib.sha256(shop.encode()).hexdigest()[:20]

def subscription_key(shop):
    # Stable across known aliases, punctuation/case and database spellings.
    canonical = resolve_shop(shop) or shop
    return hashlib.sha256(normalize(canonical).encode()).hexdigest()[:32]

def notification_keyboard(p):
    kb = InlineKeyboardBuilder.from_markup(promo_keyboard(p))
    kb.row(InlineKeyboardButton(text="🔕 Отключить уведомления магазина",
                               callback_data=f"subs:off:{subscription_key(p['shop'])}"))
    kb.row(InlineKeyboardButton(text="🔔 Мои подписки", callback_data="subs:home"))
    return kb.as_markup()

def make_notifications(store, db):
    return NotificationService(store, db, subscription_key, promo_text, notification_keyboard, allowed_shop=allowed_shop) if store else None

PAGE_SIZE = 12

def catalog_home_keyboard(catalog):
    kb = InlineKeyboardBuilder()
    kb.row(InlineKeyboardButton(text="🎟 Есть промокоды", callback_data="catalog:active:0"))
    kb.row(InlineKeyboardButton(text="🔎 Найти магазин", callback_data="catalog:search"),
           InlineKeyboardButton(text="📋 Все магазины", callback_data="catalog:all:0"))
    for scope, label in CATEGORY_LABELS.items():
        kb.button(text=label, callback_data=f"catalog:{scope}:0")
    kb.adjust(1, 2, 2, 2, 2, 2, 2, 2)
    kb.row(InlineKeyboardButton(text="🔔 Мои подписки", callback_data="subs:home"))
    kb.row(InlineKeyboardButton(text="🔥 Новые промокоды", callback_data="latest"))
    return kb.as_markup()

def catalog_title(catalog):
    return (f"Выбери магазин или категорию. В каталоге {len(catalog.shops)} магазинов и сервисов, "
            f"из них с опубликованными активными промокодами — {catalog.count_active()}.\n"
            "✅ — есть активный промокод. Если отметки нет, пока нет опубликованных активных кодов.")

def back_keyboard():
    kb = InlineKeyboardBuilder()
    kb.button(text="◀️ Каталог магазинов", callback_data="catalog:home")
    return kb.as_markup()

def shop_keyboard(catalog, names, page=0, scope="all", paginate=True):
    kb = InlineKeyboardBuilder()
    page = max(0, min(page, (len(names) - 1) // PAGE_SIZE))
    for shop in names[page * PAGE_SIZE:(page + 1) * PAGE_SIZE]:
        active = catalog.is_active(shop)
        marker = " ✅" if active else ""
        kb.button(text=(icon(shop) + " " + shop)[:58] + marker, callback_data=f"shopid:{shop_key(shop)}",
                  **({"style": "success"} if active and scope != "active" else {}))
    kb.adjust(2)
    nav = []
    if paginate and page > 0:
        nav.append(InlineKeyboardButton(text="◀️ Назад", callback_data=f"catalog:{scope}:{page-1}"))
    if paginate and (page + 1) * PAGE_SIZE < len(names):
        nav.append(InlineKeyboardButton(text="Далее ▶️", callback_data=f"catalog:{scope}:{page+1}"))
    if nav:
        kb.row(*nav)
    if scope != "search":
        kb.row(InlineKeyboardButton(text="🔎 Найти магазин", callback_data="catalog:search"))
    kb.row(InlineKeyboardButton(text="◀️ Каталог", callback_data="catalog:home"))
    return kb.as_markup()

def catalog_page(catalog, scope, page):
    names = catalog.names(scope)
    last = max(0, (len(names) - 1) // PAGE_SIZE)
    page = max(0, min(page, last))
    title = {"all": "Все магазины", "active": "🎟 Есть промокоды"}.get(scope, CATEGORY_LABELS.get(scope, "Магазины"))
    if not names:
        text = f"{title}\n\nПока нет магазинов с опубликованными кодами." if scope == "active" else f"{title}\n\nПока нет магазинов в этой категории."
    else:
        text = f"{title} — {len(names)}. Страница {page + 1}/{last + 1}."
        if scope != "active":
            text += "\n✅ — есть активный промокод."
    return text, shop_keyboard(catalog, names, page, scope)

async def acknowledge_callback(call, *args, **kwargs):
    """Navigation must still work when a delayed callback cannot be acknowledged."""
    try:
        await call.answer(*args, **kwargs)
    except TelegramBadRequest as exc:
        error = str(exc).casefold()
        if "query is too old" not in error and "query id is invalid" not in error:
            raise
        logging.getLogger(__name__).info("Callback acknowledgement expired; continuing handler")

class AccessAndRateLimit(BaseMiddleware):
    """Only direct chats, public reads when enabled; bounded temporary rate counters."""
    def __init__(self, admins, public, audience=None):
        self.admins = admins
        self.public = public
        self.recent = OrderedDict()
        self.audience = audience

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
                    await acknowledge_callback(event, "Слишком часто. Попробуй через несколько секунд.")
                return None
            times.append(now)
            self.recent[user_id] = times
        result = await handler(event, data)
        if self.public and self.audience and user_id not in self.admins and not event.from_user.is_bot:
            try:
                await asyncio.to_thread(self.audience.observe, user_id, today())
            except Exception:
                # Analytics is optional: never interrupt catalog delivery or log personal data.
                logging.getLogger(__name__).warning("Audience aggregation unavailable")
        return result

def make_dispatcher(db, admins, disposable=False, public=True, discovery=None, notifications=None, audience=None):
    dp = Dispatcher()
    public = public and not disposable
    access = AccessAndRateLimit(admins, public, audience)
    dp.message.outer_middleware(access)
    dp.callback_query.outer_middleware(access)

    async def catalog():
        return ShopCatalog(await asyncio.to_thread(db.shop_names))

    async def render_catalog(message, text, markup):
        try:
            await message.edit_text(text, reply_markup=markup, parse_mode=None)
        except TelegramAPIError:
            # Very old buttons may be attached to a non-editable message.
            await message.answer(text, reply_markup=markup, parse_mode=None)

    def is_admin(message):
        return bool(message.from_user and message.from_user.id in admins and message.chat.type == "private")

    async def require_admin(message):
        if not is_admin(message):
            await message.answer("Эта команда доступна только владельцу.")
            return False
        return True

    async def show(message, promos, empty="Пока нет опубликованных промокодов.", back=False):
        promos = [p for p in promos if allowed_shop(p["shop"])]
        if not promos:
            await message.answer(empty, reply_markup=back_keyboard() if back else None, parse_mode=None)
        for p in promos:
            await message.answer(promo_text(p), reply_markup=promo_keyboard(p, back=back), parse_mode="HTML")

    async def show_shop(message, snapshot, name):
        canonical = snapshot.resolve(name)
        if canonical is None:
            await message.answer("Магазин убран из каталога или не найден. Открой /shops.", reply_markup=back_keyboard())
            return
        if notifications and canonical in snapshot.shops:
            key = subscription_key(canonical)
            try:
                subscribed = await asyncio.to_thread(notifications.store.is_subscribed, message.chat.id, key)
                kb = InlineKeyboardBuilder()
                if subscribed:
                    kb.button(text="🔕 Отписаться", callback_data=f"subs:off:{key}")
                else:
                    kb.button(text="🔔 Подписаться на новые промокоды", callback_data=f"subs:on:{shop_key(canonical)}")
                kb.button(text="🔔 Мои подписки", callback_data="subs:home")
                kb.adjust(1)
                text = (f"{canonical} — уведомления включены." if subscribed else
                        f"Хочешь получать сообщения о новых опубликованных промокодах магазина {canonical}? "
                        "Нажимая «Подписаться», ты соглашаешься на эти уведомления в Telegram. "
                        "Мы сохраняем только ID чата, выбранный магазин и время согласия, необходимые для рассылки. "
                        "Отключить уведомления можно в любой момент в «Мои подписки».")
                await message.answer(text, reply_markup=kb.as_markup(), parse_mode=None)
            except Exception:
                logging.getLogger(__name__).warning("Subscription menu temporarily unavailable")
        rows = []
        for db_name in snapshot.records(canonical):
            rows.extend(await asyncio.to_thread(db.get, shop=db_name))
        rows.sort(key=lambda row: row["id"], reverse=True)
        if rows:
            # One graphic per opened shop, not one image for every promo.
            # Text cards remain searchable, copyable and usable if artwork fails.
            try:
                artwork = await asyncio.to_thread(header_image, canonical)
                if artwork:
                    await message.answer_photo(BufferedInputFile(artwork, filename="shop.jpg"))
            except (OSError, KeyError, ValueError, BadZipFile, TelegramAPIError):
                logging.getLogger(__name__).warning("Shop artwork unavailable; showing text cards")
        await show(message, rows[:10],
                   f"Для магазина {canonical} пока нет актуальных предложений.", back=True)

    @dp.message(CommandStart())
    async def start(message: Message):
        text = ("🎁 <b>Промокоды 24/7</b>\n"
                + ("Открытая бета-версия. Бесплатно для всех.\n\n" if public else "Закрытая пробная версия.\n\n")
                + "Выбери магазин или команду:\n/latest — свежие предложения\n"
                  "/shops — каталог и категории\n/shops название — найти магазин\n"
                  "/search слово — поиск промокодов\n\n"
                  "Каталог регулярно пополняется. Проверяем условия и сроки по официальным источникам. "
                  "Если кодов нет, загляни позже. Условия акции проверяй в магазине.")
        if audience:
            text += "\n\nСтатистика использования: только сводная оценка аудитории, без сохранения ID посетителей."
        if is_admin(message):
            text += "\n\n🔐 <b>Меню владельца</b>\n/add — добавить код\n/remove — скрыть код\n/stats — статистика каталога и аудитории\n/find — проверить источник\n/candidates — найденные коды"
            if disposable:
                text += "\n⚠️ Локальная демо-база может очиститься при перезапуске."
        try:
            if WELCOME_IMAGE.is_file():
                await message.answer_photo(FSInputFile(WELCOME_IMAGE))
        except (OSError, TelegramAPIError) as exc:
            # The normal text menu remains available if a photo cannot be uploaded.
            logging.getLogger(__name__).warning("Welcome image unavailable (%s)", type(exc).__name__)
        snapshot = await catalog()
        await message.answer(text + "\n\n" + catalog_title(snapshot),
                             reply_markup=catalog_home_keyboard(snapshot), parse_mode="HTML")

    @dp.message(Command("shops"))
    async def shops(message: Message):
        snapshot = await catalog()
        parts = (message.text or "").split(maxsplit=1)
        query = parts[1].strip() if len(parts) > 1 else ""
        if not query:
            await message.answer(catalog_title(snapshot), reply_markup=catalog_home_keyboard(snapshot))
            return
        if len(query) > 100:
            await message.answer("Напиши короткое название, до 100 символов: /shops Озон", reply_markup=back_keyboard())
            return
        names = snapshot.find(query)
        if not names:
            await message.answer("Магазин не найден. Попробуй другое написание: /shops Озон или /shops Ozon.",
                                 reply_markup=back_keyboard())
            return
        text = f"Найдено магазинов: {len(names)}. ✅ — есть активный промокод."
        if len(names) > PAGE_SIZE:
            text += f" Показаны первые {PAGE_SIZE}; уточни название для остальных."
        await message.answer(text, reply_markup=shop_keyboard(snapshot, names, scope="search", paginate=False))

    @dp.callback_query(F.data == "catalog:home")
    async def catalog_home(call: CallbackQuery):
        await acknowledge_callback(call)
        snapshot = await catalog()
        await render_catalog(call.message, catalog_title(snapshot), catalog_home_keyboard(snapshot))

    @dp.callback_query(F.data == "catalog:search")
    async def catalog_search(call: CallbackQuery):
        await acknowledge_callback(call)
        await call.message.answer("Чтобы найти магазин, отправь /shops и его название. Например:\n"
                                  "/shops Озон\n/shops Wildberries\n/shops Ситилинк",
                                  reply_markup=back_keyboard())

    @dp.callback_query(F.data.startswith("catalog:"))
    async def selected_catalog_page(call: CallbackQuery):
        await acknowledge_callback(call)
        parts = call.data.split(":")
        if len(parts) != 3:
            return
        _, scope, suffix = parts
        if scope in {"other", "gifts", "auto", "fashion", "beauty", "home", "books", "travel"}:
            await render_catalog(call.message, "Этот раздел убран. Выбери магазин из нового каталога.", back_keyboard())
            return
        if scope not in {"all", "active", *CATEGORY_LABELS} or not suffix.isascii() or not suffix.isdigit() or len(suffix) > 5:
            return
        text, markup = catalog_page(await catalog(), scope, int(suffix))
        await render_catalog(call.message, text, markup)

    async def subscriptions_menu(message, page=0, edit=False):
        if not notifications:
            text = "Уведомления пока не активированы. Каталог и поиск промокодов по-прежнему доступны."
            markup = back_keyboard()
        else:
            try:
                stored_rows = await asyncio.to_thread(notifications.store.list, message.chat.id)
                rows = [row for row in stored_rows if allowed_shop(row["shop_name"])]
            except Exception:
                logging.getLogger(__name__).warning("Subscription list temporarily unavailable")
                await message.answer("Подписки временно недоступны. Попробуй позже.", reply_markup=back_keyboard())
                return
            kb = InlineKeyboardBuilder()
            last = max(0,(len(rows)-1)//PAGE_SIZE)
            page = max(0,min(page,last))
            for row in rows[page*PAGE_SIZE:(page+1)*PAGE_SIZE]:
                kb.button(text=("🔕 "+row["shop_name"])[:60], callback_data=f"subs:off:{row['shop_key']}")
            kb.adjust(1)
            nav = []
            if page:
                nav.append(InlineKeyboardButton(text="◀️ Назад", callback_data=f"subs:page:{page-1}"))
            if page < last:
                nav.append(InlineKeyboardButton(text="Далее ▶️", callback_data=f"subs:page:{page+1}"))
            if nav:
                kb.row(*nav)
            if stored_rows:
                kb.row(InlineKeyboardButton(text="🔕 Отключить все подписки", callback_data="subs:clear"))
            kb.row(InlineKeyboardButton(text="➕ Выбрать магазины", callback_data="catalog:home"))
            markup = kb.as_markup()
            text = (f"🔔 Мои подписки: {len(rows)}. Страница {page+1}/{last+1}.\n"
                    "Уведомления приходят только о новых кодах выбранных магазинов. "
                    "Нажми магазин, чтобы отключить его уведомления." if rows else
                    "🔔 Мои подписки\nПока подписок нет. Выбери магазин в каталоге и включи уведомления о новых промокодах.")
        if edit:
            await render_catalog(message,text,markup)
        else:
            await message.answer(text,reply_markup=markup,parse_mode=None)

    @dp.message(Command("subscriptions"))
    async def subscriptions_command(message: Message):
        await subscriptions_menu(message)

    @dp.callback_query(F.data == "subs:home")
    async def subscriptions_home(call: CallbackQuery):
        await acknowledge_callback(call)
        await subscriptions_menu(call.message, edit=True)

    @dp.callback_query(F.data.startswith("subs:page:"))
    async def subscriptions_page(call: CallbackQuery):
        await acknowledge_callback(call)
        suffix = call.data.split(":")[-1]
        if suffix.isascii() and suffix.isdigit() and len(suffix) <= 5:
            await subscriptions_menu(call.message, int(suffix), edit=True)

    @dp.callback_query(F.data.startswith("subs:on:"))
    async def subscription_on(call: CallbackQuery):
        await acknowledge_callback(call)
        if not notifications:
            await subscriptions_menu(call.message)
            return
        snapshot = await catalog()
        key = call.data.split(":")[-1]
        name = next((name for name in snapshot.shops if shop_key(name)==key), None)
        if not name:
            await call.message.answer("Магазин не найден. Открой /shops.", reply_markup=back_keyboard())
            return
        try:
            await notifications.subscribe(call.message.chat.id,subscription_key(name),name)
        except Exception:
            logging.getLogger(__name__).warning("Could not save subscription")
            await call.message.answer("Не удалось включить уведомления. Попробуй позже.")
            return
        await subscriptions_menu(call.message,edit=True)

    @dp.callback_query(F.data.startswith("subs:off:"))
    async def subscription_off(call: CallbackQuery):
        await acknowledge_callback(call)
        if not notifications:
            await subscriptions_menu(call.message)
            return
        key = call.data.split(":")[-1]
        if not re.fullmatch(r"[a-f0-9]{32}", key):
            return
        try:
            await notifications.unsubscribe(call.message.chat.id,key)
        except Exception:
            logging.getLogger(__name__).warning("Could not remove subscription")
            await call.message.answer("Не удалось отключить уведомления. Попробуй ещё раз.")
            return
        await subscriptions_menu(call.message,edit=True)

    @dp.callback_query(F.data == "subs:clear")
    async def subscription_clear(call: CallbackQuery):
        await acknowledge_callback(call)
        if not notifications:
            await subscriptions_menu(call.message)
            return
        try:
            await notifications.unsubscribe(call.message.chat.id)
        except Exception:
            logging.getLogger(__name__).warning("Could not remove subscriptions")
            await call.message.answer("Не удалось отключить все уведомления. Попробуй ещё раз.")
            return
        await subscriptions_menu(call.message,edit=True)

    @dp.message(Command("latest"))
    async def latest(message: Message):
        snapshot = await catalog()
        await show(message, await asyncio.to_thread(db.get, shops=snapshot.active_db_names()))

    @dp.callback_query(F.data == "latest")
    async def latest_callback(call: CallbackQuery):
        await acknowledge_callback(call)
        snapshot = await catalog()
        await show(call.message, await asyncio.to_thread(db.get, limit=5, shops=snapshot.active_db_names()))

    @dp.callback_query(F.data.startswith("shops:"))
    async def shop_page(call: CallbackQuery):
        suffix = call.data.split(":", 1)[1]
        await acknowledge_callback(call)
        if suffix.isascii() and suffix.isdigit() and len(suffix) <= 5:
            text, markup = catalog_page(await catalog(), "all", int(suffix))
            await render_catalog(call.message, text, markup)

    @dp.callback_query(F.data.startswith("shopid:"))
    async def shop_by_id(call: CallbackQuery):
        await acknowledge_callback(call)
        key = call.data.split(":", 1)[1]
        snapshot = await catalog()
        # Resolve older spellings only if they belong to the approved list.
        shop = next((name for name in snapshot.callback_names() if shop_key(name) == key), None)
        if shop is None:
            await call.message.answer("Магазин убран из каталога или не найден. Открой /shops.", reply_markup=back_keyboard())
            return
        await show_shop(call.message, snapshot, shop)

    @dp.callback_query(F.data.startswith("shop:"))
    async def shop_callback(call: CallbackQuery):
        await acknowledge_callback(call)
        shop = call.data.split(":", 1)[1]
        await show_shop(call.message, await catalog(), shop)

    @dp.message(Command("search"))
    async def search(message: Message):
        query = message.text.partition(" ")[2].strip()
        if not query or len(query) > 100:
            await message.answer("Напиши короткий запрос (до 100 символов): /search смартфон")
            return
        snapshot = await catalog()
        # A known alias should locate the store even if the database uses another spelling.
        canonical = snapshot.resolve(query)
        if canonical:
            rows = await asyncio.to_thread(db.get, shops=snapshot.records(canonical))
        else:
            rows = await asyncio.to_thread(db.get, query=query, shops=snapshot.active_db_names())
        await show(message, rows, "Ничего не найдено.")

    @dp.message(Command("add"))
    async def add(message: Message):
        if not await require_admin(message):
            return
        parts = [x.strip() for x in message.text.partition(" ")[2].split("|")]
        if len(parts) not in (6, 11):
            await message.answer("Формат:\n/add Магазин | КОД | скидка | условия | ссылка | YYYY-MM-DD\n"
                                 "Если есть подтверждённая цена конкретного товара, добавь ещё пять полей:"
                                 "\n| товар | цена без кода | расчётная цена с кодом | дата проверки YYYY-MM-DD | HTTPS-ссылка на товар"
                                 "\nДобавляй только проверенные предложения. Если срока нет, оставь шестое поле пустым.")
            return
        shop, code, discount, description, url, expires = parts[:6]
        if not all((shop, code, discount, description)) or any(len(v) > 500 for v in parts) or len(code) > 64:
            await message.answer("Заполни магазин, код, скидку и условия (код до 64 символов).")
            return
        if not allowed_shop(shop):
            await message.answer("Этот магазин не входит в разрешённый список. Выбери популярный магазин через /shops.")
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
        if len(parts) == 11:
            try:
                example = price_example(*parts[6:])
            except ValueError as exc:
                await message.answer(str(exc))
                return
            description += "\n\n" + example
        published_at = now_us() if notifications else None
        new_id = await asyncio.to_thread(db.add, shop, code, discount, description, url, expires)
        queued_failure = False
        if notifications and new_id is not None:
            try:
                await notifications.enqueue(new_id, shop, code, published_at)
            except Exception:
                # The public catalog is the source of truth; never replay an uncertain event.
                queued_failure = True
                logging.getLogger(__name__).warning("New promo saved; subscription enqueue unavailable")
        await message.answer("✅ Код сохранён в каталоге. Проверка действительности — вручную." +
                             (" Уведомления по этому коду не подтверждены." if queued_failure else ""))

    @dp.message(Command("remove"))
    async def remove(message: Message):
        if not await require_admin(message):
            return
        parts = [v.strip() for v in message.text.partition(" ")[2].split("|")]
        if len(parts) != 2 or not all(parts):
            await message.answer("Формат: /remove Магазин | КОД")
            return
        if notifications:
            async with notifications.lock:
                found = await asyncio.to_thread(db.deactivate, *parts)
        else:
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
        snapshot = await catalog()
        text = f"🎟 Активных промокодов: {await asyncio.to_thread(db.count, shops=snapshot.active_db_names())}\n"
        if audience:
            try:
                started, values = await asyncio.to_thread(audience.report, today())
                text += "\n📊 Аудитория (оценка, без владельца)\n"
                for label, (visitors, interactions) in zip(("Сегодня", "На этой неделе", "В этом месяце"), values):
                    text += f"{label}: ≈ {visitors} чел. / {interactions} обращений\n"
                text += f"Учёт с {started}. До этой даты данных нет. Число людей приблизительное; сохраняются только агрегаты.\n"
            except Exception:
                text += "\nСтатистика аудитории временно недоступна.\n"
        text += ("ID чатов сохраняются только в отдельной базе при подписке на уведомления."
                 if notifications else "Личные данные пользователей не сохраняются.")
        await message.answer(text)

    @dp.message()
    async def fallback(message: Message):
        await message.answer("Нажми /start, чтобы открыть меню.")
    return dp

def make_app(bot, dp, db, secret, public_url=None, discovery=None, notifications=None, audience=None):
    if not re.fullmatch(r"[A-Za-z0-9_-]{20,256}", secret):
        raise ValueError("WEBHOOK_SECRET must be 20–256 letters, digits, hyphens or underscores")
    app = web.Application(client_max_size=1024**2, middlewares=[log_webhook])

    async def health(_request):
        return web.json_response({"status": "ok"})

    worker = None
    notification_worker = None
    diagnostic_worker = None
    async def startup(bot: Bot):
        nonlocal worker, notification_worker, diagnostic_worker
        await asyncio.to_thread(db.init)
        await asyncio.to_thread(db.init_discovery)
        if audience:
            try:
                await asyncio.to_thread(audience.init)
            except Exception:
                logging.warning("Audience aggregation initialization unavailable")
        if notifications:
            await asyncio.to_thread(notifications.store.init)
        # Registration is explicit at actual service launch, not during local tests.
        if public_url:
            expected = public_url.rstrip("/") + "/telegram"
            allowed = dp.resolve_used_update_types()
            await bot.set_webhook(expected, secret_token=secret, allowed_updates=allowed)
            DIAGNOSTICS.info("webhook_registration_complete")
            profile = await bot.get_me()
            if profile.username:
                print(f"Telegram bot ready: https://t.me/{profile.username}", flush=True)
            try:
                await bot.set_my_commands([
                    BotCommand(command="start", description="Главное меню"),
                    BotCommand(command="shops", description="Каталог и поиск магазинов"),
                    BotCommand(command="latest", description="Свежие промокоды"),
                    BotCommand(command="search", description="Поиск по каталогу"),
                    BotCommand(command="subscriptions", description="Мои подписки"),
                ])
            except Exception:
                logging.warning("Не удалось обновить список команд Telegram.")
            # Diagnostics must not delay listener readiness during a cold start.
            # This task only reads Telegram state; it never handles or ACKs updates.
            diagnostic_worker = asyncio.create_task(report_webhook_info(bot, expected, allowed))
        if discovery and discovery.configured:
            worker = asyncio.create_task(discovery.run())
        if notifications:
            notification_worker = asyncio.create_task(notifications.run(bot))

    async def stop_worker():
        for task in (diagnostic_worker, worker, notification_worker):
            if task:
                task.cancel()
                with suppress(asyncio.CancelledError):
                    await task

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
    DIAGNOSTICS.setLevel(logging.INFO)
    # aiogram's event logger may include raw update IDs and exception messages.
    # The webhook middleware above logs only finite categories and status codes.
    logging.getLogger("aiogram.event").disabled = True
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
    db = PromoDB(url, os.environ.get("DB_PATH", "trial-promos.db"),
                 general_only=os.getenv("GENERAL_PROMOS_ONLY", "1") != "0")
    bot = Bot(token)
    discovery = Discovery(db, os.getenv("ADMITAD_FEED_URL", ""))
    # Disabled by default. Never use DATABASE_URL or local SQLite as a fallback.
    public_mode = os.getenv("PUBLIC_MODE", "1") != "0"
    store = production_store(os.getenv("SUBSCRIPTIONS_ENABLED", "0") if public_mode else "0",
                             os.getenv("SUBSCRIPTIONS_DATABASE_URL", ""), url)
    notifications = make_notifications(store, db)
    # The key separates aggregate calculations from webhook authentication.
    from hmac import digest
    audience = Audience(db, digest(raw_secret.encode(), b"audience-aggregate-v1", "sha256")) if url and public_mode else None
    dp = make_dispatcher(db, admins, disposable=not bool(url), public=public_mode,
                         discovery=discovery, notifications=notifications, audience=audience)
    web.run_app(make_app(bot, dp, db, secret, public_url, discovery, notifications, audience), host="0.0.0.0",
                port=int(os.environ.get("PORT", "10000")))

if __name__ == "__main__":
    main()
