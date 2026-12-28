"""Opt-in notification storage and worker, deliberately separate from promo DB."""
import asyncio
import hashlib
import logging
import sqlite3
import time
from contextlib import contextmanager, asynccontextmanager
from urllib.parse import urlparse
from aiogram.exceptions import TelegramAPIError, TelegramForbiddenError, TelegramRetryAfter
from promo_db import PG_CONNECT_TIMEOUT, PG_SESSION_OPTIONS

LOGGER = logging.getLogger(__name__)

def now_us():
    return time.time_ns() // 1000

def event_key(shop_key, code):
    return hashlib.sha256((shop_key + "\x00" + code.casefold()).encode()).hexdigest()

class SubscriptionDB:
    """PostgreSQL in production. SQLite only when explicitly injected by tests."""
    def __init__(self, *, database_url="", test_sqlite_path=None):
        self.url = database_url.strip()
        self.path = test_sqlite_path
        if bool(self.url) == bool(self.path):
            raise ValueError("Configure exactly one subscription database")
        if self.url and not self.url.startswith(("postgresql://", "postgres://")):
            raise ValueError("Subscriptions require a separate PostgreSQL database")

    @contextmanager
    def connect(self, *, write=False):
        if self.url:
            import psycopg
            from psycopg.rows import dict_row
            with psycopg.connect(self.url, row_factory=dict_row, connect_timeout=PG_CONNECT_TIMEOUT,
                                 options=PG_SESSION_OPTIONS) as conn:
                yield conn
        else:
            conn = sqlite3.connect(self.path, timeout=10)
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA foreign_keys=ON")
            try:
                with conn:
                    if write:
                        conn.execute("BEGIN IMMEDIATE")
                    yield conn
            finally:
                conn.close()

    def execute(self, conn, sql, args=()):
        if self.url:
            sql = sql.replace("?", "%s")
        return conn.execute(sql, args)

    def init(self):
        with self.connect(write=True) as conn:
            self.execute(conn, """CREATE TABLE IF NOT EXISTS shop_subscriptions (
                chat_id BIGINT NOT NULL, shop_key TEXT NOT NULL, shop_name TEXT NOT NULL,
                consented_at BIGINT NOT NULL, PRIMARY KEY(chat_id,shop_key)
            )""")
            # No personal information in the event table; prevents replay even after deletion.
            self.execute(conn, """CREATE TABLE IF NOT EXISTS subscription_events (
                event_key TEXT PRIMARY KEY
            )""")
            self.execute(conn, """CREATE TABLE IF NOT EXISTS subscription_outbox (
                event_key TEXT NOT NULL, chat_id BIGINT NOT NULL, shop_key TEXT NOT NULL,
                consented_at BIGINT NOT NULL, promo_id BIGINT NOT NULL, queued_at BIGINT NOT NULL,
                PRIMARY KEY(event_key,chat_id),
                FOREIGN KEY(chat_id,shop_key) REFERENCES shop_subscriptions(chat_id,shop_key)
                    ON DELETE CASCADE
            )""")
            self.execute(conn, """CREATE INDEX IF NOT EXISTS subscription_shop_idx ON shop_subscriptions(shop_key)""")
            self.execute(conn, """CREATE INDEX IF NOT EXISTS subscription_queue_idx ON subscription_outbox(queued_at,event_key,chat_id)""")
            self.execute(conn, """CREATE INDEX IF NOT EXISTS subscription_queue_chat_idx ON subscription_outbox(chat_id,shop_key)""")

    def subscribe(self, chat_id, shop_key, shop_name):
        with self.connect(write=True) as conn:
            return self.execute(conn, """INSERT INTO shop_subscriptions(chat_id,shop_key,shop_name,consented_at)
                VALUES (?,?,?,?) ON CONFLICT(chat_id,shop_key) DO NOTHING""",
                (chat_id,shop_key,shop_name,now_us())).rowcount > 0

    def unsubscribe(self, chat_id, shop_key=None):
        with self.connect(write=True) as conn:
            clause = "chat_id=?" if shop_key is None else "chat_id=? AND shop_key=?"
            args = (chat_id,) if shop_key is None else (chat_id,shop_key)
            # ON DELETE CASCADE removes every pending recipient record as well.
            return self.execute(conn, "DELETE FROM shop_subscriptions WHERE "+clause, args).rowcount

    def list(self, chat_id):
        with self.connect() as conn:
            return self.execute(conn, """SELECT shop_key,shop_name,consented_at FROM shop_subscriptions
                WHERE chat_id=? ORDER BY shop_name,shop_key""", (chat_id,)).fetchall()

    def is_subscribed(self, chat_id, shop_key, consented_at=None):
        with self.connect() as conn:
            clause = "chat_id=? AND shop_key=?"
            args = (chat_id,shop_key)
            if consented_at is not None:
                clause += " AND consented_at=?"
                args += (consented_at,)
            return self.execute(conn, "SELECT 1 FROM shop_subscriptions WHERE "+clause, args).fetchone() is not None

    @asynccontextmanager
    async def delivery_guard(self, chat_id, shop_key, consented_at):
        """Postgres row lock serializes in-flight send and opt-out across processes."""
        if not self.url:
            # Local tests use a single worker and service lock.
            yield await asyncio.to_thread(self.is_subscribed, chat_id, shop_key, consented_at)
            return
        import psycopg
        async with await psycopg.AsyncConnection.connect(self.url, connect_timeout=PG_CONNECT_TIMEOUT,
                                                              options=PG_SESSION_OPTIONS) as conn:
            async with conn.transaction():
                cur = await conn.execute("""SELECT 1 FROM shop_subscriptions
                    WHERE chat_id=%s AND shop_key=%s AND consented_at=%s FOR UPDATE""",
                    (chat_id,shop_key,consented_at))
                yield await cur.fetchone() is not None

    def enqueue(self, promo_id, shop_key, code, published_at):
        """One new event only; target subscriptions granted BEFORE publication."""
        event = event_key(shop_key,code)
        with self.connect(write=True) as conn:
            inserted = self.execute(conn, """INSERT INTO subscription_events(event_key)
                VALUES (?) ON CONFLICT(event_key) DO NOTHING""", (event,)).rowcount
            if not inserted:
                return 0
            return self.execute(conn, """INSERT INTO subscription_outbox
                (event_key,chat_id,shop_key,consented_at,promo_id,queued_at)
                SELECT ?,chat_id,shop_key,consented_at,?,? FROM shop_subscriptions
                WHERE shop_key=? AND consented_at < ? ON CONFLICT(event_key,chat_id) DO NOTHING""",
                (event,promo_id,now_us(),shop_key,published_at)).rowcount

    def pop(self):
        """Claim by deleting before send: uncertain delivery is intentionally NOT retried."""
        with self.connect(write=True) as conn:
            lock = " FOR UPDATE SKIP LOCKED" if self.url else ""
            row = self.execute(conn, """SELECT * FROM subscription_outbox
                ORDER BY queued_at,event_key,chat_id LIMIT 1"""+lock).fetchone()
            if row:
                self.execute(conn, "DELETE FROM subscription_outbox WHERE event_key=? AND chat_id=?",
                             (row["event_key"],row["chat_id"]))
            return row

def production_store(enabled, subscription_url, promo_url):
    """Fail closed: no SQLite fallback, no connection to the promo database."""
    if str(enabled).strip().lower() not in ("1","true","yes"):
        return None
    if not subscription_url or not promo_url:
        raise ValueError("SUBSCRIPTIONS_DATABASE_URL and durable promo database are required")
    s,p = urlparse(subscription_url),urlparse(promo_url)
    if not s.hostname or not p.hostname or s.hostname.casefold()==p.hostname.casefold():
        raise ValueError("Subscriptions require a separately hosted PostgreSQL instance")
    return SubscriptionDB(database_url=subscription_url)

class NotificationService:
    def __init__(self, store, promo_db, canonical_key, make_text, make_markup, allowed_shop=lambda _name: True):
        self.store = store
        self.promo_db = promo_db
        self.canonical_key = canonical_key
        self.make_text = make_text
        self.make_markup = make_markup
        self.allowed_shop = allowed_shop
        # Serialize menu consent changes, enqueue, and sends within the hosting process.
        self.lock = asyncio.Lock()
        self.retry_after = 0

    async def subscribe(self, chat_id, shop_key, name):
        if not self.allowed_shop(name):
            return False
        async with self.lock:
            return await asyncio.to_thread(self.store.subscribe, chat_id, shop_key, name)

    async def unsubscribe(self, chat_id, shop_key=None):
        async with self.lock:
            return await asyncio.to_thread(self.store.unsubscribe, chat_id, shop_key)

    async def enqueue(self, promo_id, shop, code, published_at):
        if not self.allowed_shop(shop) or not self.promo_db.publicly_visible(shop, code):
            return 0
        async with self.lock:
            # Even an old alias or case-spelling of a previously published code is not new.
            prior = await asyncio.to_thread(self.promo_db.previous_shops_for_code, promo_id, code)
            key = self.canonical_key(shop)
            if any(self.canonical_key(name) == key for name in prior):
                return 0
            return await asyncio.to_thread(self.store.enqueue, promo_id, key, code, published_at)

    async def process_one(self, bot):
        async with self.lock:
            row = await asyncio.to_thread(self.store.pop)
            if not row:
                return False
            promo = await asyncio.to_thread(self.promo_db.get_active_by_id, row["promo_id"])
            if not promo or not self.allowed_shop(promo["shop"]) or self.canonical_key(promo["shop"]) != row["shop_key"]:
                return True
            try:
                async with self.store.delivery_guard(row["chat_id"], row["shop_key"], row["consented_at"]) as allowed:
                    if not allowed:
                        return True
                    # Re-read the promo immediately before delivery, after acquiring the consent lock.
                    current = await asyncio.to_thread(self.promo_db.get_active_by_id, row["promo_id"])
                    if not current or not self.allowed_shop(current["shop"]):
                        return True
                    await bot.send_message(row["chat_id"], "🔔 Новый промокод выбранного магазина\n\n"+self.make_text(current),
                                           reply_markup=self.make_markup(current), parse_mode="HTML")
            except TelegramForbiddenError:
                # The bot was blocked; remove all personal subscription/queue records.
                await asyncio.to_thread(self.store.unsubscribe, row["chat_id"])
            except TelegramRetryAfter as exc:
                self.retry_after = max(self.retry_after, exc.retry_after)
            except TelegramAPIError:
                # Uncertain or failed delivery must not cause another attempt.
                LOGGER.warning("Subscription notification not confirmed; discarded")
            return True

    async def run(self, bot):
        # At most one send attempt per second, pause when empty or on rate limit.
        while True:
            try:
                processed = await self.process_one(bot)
            except asyncio.CancelledError:
                raise
            except Exception:
                LOGGER.warning("Subscription worker temporarily unavailable")
                await asyncio.sleep(10)
                continue
            pause = max(self.retry_after, 1 if processed else 5)
            self.retry_after = 0
            await asyncio.sleep(pause)
