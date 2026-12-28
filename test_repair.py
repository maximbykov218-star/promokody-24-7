"""Offline regression tests for bounded PostgreSQL sessions and redacted diagnostics."""
import asyncio
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer
from aiogram import Bot
from aiogram.methods import GetMe, GetWebhookInfo, SetWebhook, SetMyCommands
from aiogram.types import WebhookInfo, User

from promo_db import PG_CONNECT_TIMEOUT, PG_SESSION_OPTIONS, PromoDB
from subscriptions import SubscriptionDB
from test_trial import FakeTelegram, SECRET
from trial_bot import log_webhook, make_app, make_dispatcher, report_webhook_info, webhook_error_category


class DatabaseSettingsTests(unittest.TestCase):
    def test_promo_and_subscription_use_bounded_sessions(self):
        dsn = "postgresql://test@localhost/test"
        self.assertEqual(PG_CONNECT_TIMEOUT, 8)
        self.assertIn("statement_timeout=10000", PG_SESSION_OPTIONS)
        self.assertIn("lock_timeout=5000", PG_SESSION_OPTIONS)
        with patch("psycopg.connect") as connect:
            with PromoDB(database_url=dsn).connect():
                pass
            with SubscriptionDB(database_url=dsn).connect():
                pass
            self.assertEqual(connect.call_count, 2)
            for call in connect.call_args_list:
                self.assertEqual(call.kwargs["connect_timeout"], PG_CONNECT_TIMEOUT)
                self.assertEqual(call.kwargs["options"], PG_SESSION_OPTIONS)


class StartupTelegram(FakeTelegram):
    async def make_request(self, bot, method, timeout=None):
        if isinstance(method, (SetWebhook, GetWebhookInfo, GetMe, SetMyCommands)):
            self.sent.append(method)
            if isinstance(method, GetWebhookInfo):
                return WebhookInfo(url="https://hidden.example/token-shaped-secret", has_custom_certificate=False,
                                   pending_update_count=17, allowed_updates=["message"],
                                   last_error_message="Wrong response 401: sensitive-token-shaped-secret")
            if isinstance(method, GetMe):
                return User(id=123456789, is_bot=True, first_name="Robot", username="fixture_bot")
            return True
        return await super().make_request(bot, method, timeout)


class RepairTests(unittest.IsolatedAsyncioTestCase):
    async def test_startup_keeps_webhook_settings_and_logs_safe_info(self):
        session = StartupTelegram()
        bot = Bot("123456789:TEST_TOKEN_NOT_REAL", session=session)
        with tempfile.TemporaryDirectory() as d:
            db = PromoDB(db_path=str(Path(d) / "test.db"))
            dp = make_dispatcher(db, {42})
            client = TestClient(TestServer(make_app(bot, dp, db, SECRET, "https://expected.example")))
            try:
                with self.assertLogs("promo.diagnostics", level="INFO") as logs:
                    await client.start_server()
                    # Wait for the independent read-only diagnostic without relying on event order.
                    for _ in range(100):
                        if any("webhook_info endpoint=" in line for line in logs.output):
                            break
                        await asyncio.sleep(.01)
                first = session.sent[0]
                self.assertIsInstance(first, SetWebhook)
                self.assertEqual(first.url, "https://expected.example/telegram")
                self.assertEqual(first.secret_token, SECRET)
                self.assertIsNone(first.drop_pending_updates)
                self.assertTrue(any(isinstance(method, GetWebhookInfo) for method in session.sent))
                out = " ".join(logs.output)
                self.assertIn("endpoint=other pending=17", out)
                self.assertIn("allowed_updates_match=False", out)
                self.assertIn("last_error=http_401",out)
                for private in (SECRET,"expected.example","hidden.example","sensitive-token-shaped-secret"):
                    self.assertNotIn(private,out)
            finally:
                await client.close()

    async def test_pending_diagnostic_does_not_block_startup_and_is_cancelled(self):
        session = StartupTelegram()
        bot = Bot("123456789:TEST_TOKEN_NOT_REAL", session=session)
        started = asyncio.Event()
        stopped = asyncio.Event()
        async def pending_diagnostic(*_args):
            started.set()
            try:
                await asyncio.Event().wait()
            finally:
                stopped.set()
        with tempfile.TemporaryDirectory() as d:
            db = PromoDB(db_path=str(Path(d) / "test.db"))
            dp = make_dispatcher(db, {42})
            with patch("trial_bot.report_webhook_info", side_effect=pending_diagnostic):
                client = TestClient(TestServer(make_app(bot, dp, db, SECRET, "https://expected.example")))
                try:
                    await asyncio.wait_for(client.start_server(), timeout=1)
                    await asyncio.wait_for(started.wait(), timeout=1)
                    health = await client.get("/healthz")
                    self.assertEqual(health.status, 200)
                    self.assertFalse(stopped.is_set())
                finally:
                    await asyncio.wait_for(client.close(), timeout=1)
                self.assertTrue(stopped.is_set())

    async def test_failed_info_is_nonfatal_and_no_raw_error_is_logged(self):
        bot = SimpleNamespace(get_webhook_info=AsyncMock(side_effect=RuntimeError("SECRET-DSN")))
        with self.assertLogs("promo.diagnostics", level="WARNING") as logs:
            await report_webhook_info(bot, "https://expected.example", ["message"])
        self.assertIn("webhook_info_unavailable category=other",logs.output[0])
        self.assertNotIn("SECRET-DSN",logs.output[0])
        self.assertEqual(webhook_error_category("connection timed out at PRIVATE_URL"),"timeout")

    async def test_ingress_middleware_does_not_log_body_or_headers_or_errors(self):
        app = web.Application(middlewares=[log_webhook])
        async def route(req):
            if req.headers.get("X-Telegram-Bot-Api-Secret-Token") != "fixture-private":
                return web.Response(status=401)
            raise RuntimeError("credential-shaped private text")
        app.router.add_post("/telegram", route)
        async with TestClient(TestServer(app)) as client:
            with self.assertLogs("promo.diagnostics", level="INFO") as logs:
                unauthorized = await client.post("/telegram?private=SECRET_QUERY", json={"chat_id":1234})
                err = await client.post("/telegram", json={"text":"SECRET_BODY"},
                                        headers={"X-Telegram-Bot-Api-Secret-Token":"fixture-private"})
            self.assertEqual(unauthorized.status,401)
            self.assertEqual(err.status,500)
            self.assertEqual(await err.text(), "Webhook processing failed")
            out = " ".join(logs.output)
            self.assertIn("status=401",out)
            self.assertIn("category=other",out)
            for private in ("SECRET_QUERY","SECRET_BODY","fixture-private","credential-shaped","1234"):
                self.assertNotIn(private,out)

    async def test_subscription_async_delivery_lock_uses_bounded_postgres(self):
        store = SubscriptionDB(database_url="postgresql://test@localhost/sub")
        conn = MagicMock()
        conn.__aenter__.return_value = conn
        conn.transaction.return_value = MagicMock()
        cursor = SimpleNamespace(fetchone=AsyncMock(return_value=(1,)))
        conn.execute = AsyncMock(return_value=cursor)
        with patch("psycopg.AsyncConnection.connect", new_callable=AsyncMock, return_value=conn) as connect:
            async with store.delivery_guard(1,"x",1) as allowed:
                self.assertTrue(allowed)
            self.assertEqual(connect.call_args.kwargs["connect_timeout"], PG_CONNECT_TIMEOUT)
            self.assertEqual(connect.call_args.kwargs["options"], PG_SESSION_OPTIONS)


class GeneralPromosTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.path = str(Path(self.temp.name) / "promos.db")
        self.db = PromoDB(db_path=self.path)
        self.db.init()
        self.general_id = self.db.add("Ozon", "GENERAL", "10%", "Whole order", "", "2099-12-31")
        self.hidden_id = self.db.add("Ozon", "happyyear27", "10%", "Hidden title", "", "2099-12-31")
        self.wb_hidden_id = self.db.add("WB", "petvip5", "5%", "Hidden label", "", "2099-12-31")
        self.db.add("Ситилинк", "ПЕРВЫЙЗАКАЗ", "15%", "Broad category", "", "2099-12-31")
        self.db.add("Ситилинк", "ЗИМА", "10%", "Hidden label", "", "2099-12-31")
        self.session = FakeTelegram()
        self.bot = Bot("123456789:TEST_TOKEN_NOT_REAL", session=self.session)
        self.dp = make_dispatcher(self.db, {42})
        self.client = TestClient(TestServer(make_app(self.bot, self.dp, self.db, SECRET)))
        await self.client.start_server()
        self.n = 0

    async def asyncTearDown(self):
        await self.client.close()
        self.temp.cleanup()

    async def post(self, text, uid=43):
        self.n += 1
        data = {"update_id": self.n, "message": {"message_id": self.n, "date": 1700000000,
                "from": {"id": uid, "is_bot": False, "first_name": "Test"},
                "chat": {"id": uid, "type": "private"}, "text": text,
                "entities": [{"type": "bot_command", "offset": 0, "length": len(text.split()[0])}]}}
        return await self.client.post("/telegram", json=data, headers={"X-Telegram-Bot-Api-Secret-Token": SECRET})

    async def callback(self, key):
        self.n += 1
        data = {"update_id": self.n, "callback_query": {"id": f"cb{self.n}",
                "from": {"id": 43, "is_bot": False, "first_name": "Test"}, "chat_instance": "private",
                "data": key, "message": {"message_id": 1, "date": 1700000000,
                    "chat": {"id": 43, "type": "private"}, "text": "Menu"}}}
        return await self.client.post("/telegram", json=data, headers={"X-Telegram-Bot-Api-Secret-Token": SECRET})

    def test_exact_matching_and_reversible_visibility_before_limit(self):
        self.assertEqual(self.db.get(shop="Ozon", limit=1)[0]["code"], "GENERAL")
        self.assertEqual(self.db.get(query="HAPPYyear27"), [])
        self.assertEqual(self.db.get(query="Hidden label"), [])
        self.assertEqual(self.db.count(), 2)
        self.assertEqual(self.db.count(shops=["WB"]), 0)
        self.assertEqual(set(self.db.shop_names()), {"Ozon", "Ситилинк"})
        self.assertIsNone(self.db.get_active_by_id(self.hidden_id))
        self.assertIsNotNone(self.db.get_active_by_id(self.general_id))
        raw = PromoDB(db_path=self.path, general_only=False)
        self.assertEqual(raw.count(), 5)
        self.assertEqual(raw.get_active_by_id(self.wb_hidden_id)["active"], 1)
        self.assertIn("WB", raw.shop_names())
        self.assertTrue(self.db.publicly_visible("Ozon", "petvip5"))  # same code, unrelated shop

    async def test_latest_search_stats_shop_and_active_catalog_hide_narrow(self):
        from aiogram.methods import SendMessage
        from trial_bot import shop_key
        self.assertEqual((await self.post("/latest")).status, 200)
        self.assertEqual((await self.callback("latest")).status, 200)
        sent_text = " ".join(m.text for m in self.session.sent if isinstance(m, SendMessage))
        self.assertIn("GENERAL",sent_text)
        self.assertIn("ПЕРВЫЙЗАКАЗ",sent_text)
        for forbidden in ("happyyear27", "petvip5", "ЗИМА", "Hidden label"):
            self.assertNotIn(forbidden,sent_text)
        self.assertEqual((await self.post("/search happyyear27")).status, 200)
        self.assertIn("Ничего не найдено", self.session.sent[-1].text)
        self.assertEqual((await self.post("/stats", uid=42)).status,200)
        self.assertIn("Активных промокодов: 2",self.session.sent[-1].text)
        self.assertEqual((await self.callback("catalog:active:0")).status,200)
        buttons = [b.text for row in self.session.sent[-1].reply_markup.inline_keyboard for b in row]
        self.assertFalse(any("Wildberries" in s for s in buttons))
        self.assertTrue(any("Ozon" in s for s in buttons))
        self.assertEqual((await self.callback("shopid:" + shop_key("Wildberries"))).status,200)
        self.assertIn("пока нет актуальных предложений",self.session.sent[-1].text)
        self.assertEqual((await self.callback("shopid:" + shop_key("Ситилинк"))).status,200)
        self.assertIn("ПЕРВЫЙЗАКАЗ",self.session.sent[-1].text)
        self.assertNotIn("ЗИМА",self.session.sent[-1].text)

    async def test_hidden_publications_do_not_enqueue_or_send_old_outbox(self):
        from trial_bot import make_notifications, subscription_key
        from subscriptions import now_us
        store = SubscriptionDB(test_sqlite_path=str(Path(self.temp.name) / "subs.db"))
        store.init()
        service = make_notifications(store, self.db)
        key = subscription_key("Ozon")
        store.subscribe(77, key, "Ozon")
        # The new policy skips known narrow publications.
        self.assertEqual(await service.enqueue(self.hidden_id,"Ozon","happyyear27",now_us()+100000),0)
        # Simulate a queued notification from before activation of the filter.
        self.assertEqual(store.enqueue(self.hidden_id,key,"happyyear27",now_us()+100000),1)
        before = len(self.session.sent)
        self.assertTrue(await service.process_one(self.bot))
        self.assertEqual(len(self.session.sent),before)
        self.assertEqual(await service.enqueue(self.general_id,"Ozon","GENERAL",now_us()+100000),1)
        self.assertTrue(await service.process_one(self.bot))
        self.assertIn("GENERAL",self.session.sent[-1].text)

    async def test_regional_code_denylist_is_exact_and_all_public_paths_are_filtered(self):
        from aiogram.methods import SendMessage
        from trial_bot import shop_key, make_notifications, subscription_key
        from subscriptions import now_us
        regional = (("Якитория", "HOLIDAY"), ("Lenta", "ВЛЕНТЕ"),
                    ("Dodo Pizza", "MAGIC27"), ("Додо Пицца", "SK1799T"),
                    ("Додо Пицца", "H5ZD8"), ("Додо Пицца", "X6SE3"),
                    ("Yandex Eda", "300ROBOT"), ("Citilink", "ВЫГОДА"))
        ids = []
        for shop, code in regional:
            ids.append(self.db.add(shop, code.lower(), "10%", "Region-only fixture", "", "2099-12-31"))
        self.assertEqual(self.db.count(),2)
        self.assertEqual(set(self.db.shop_names()), {"Ozon","Ситилинк"})
        self.assertTrue(self.db.publicly_visible("Ozon","HOLIDAY"))  # pair-specific, not global code blacklist
        self.assertEqual(self.db.get(query="Region-only fixture"),[])
        for (shop, code), promo_id in zip(regional, ids):
            self.assertFalse(self.db.publicly_visible(shop, code))
            self.assertIsNone(self.db.get_active_by_id(promo_id))
        for command in ("/latest", "/search Region-only"):
            self.session.sent.clear()
            self.assertEqual((await self.post(command, uid=90)).status,200)
            out = " ".join(m.text for m in self.session.sent if isinstance(m,SendMessage))
            self.assertNotIn("Region-only",out)
            for _shop,code in regional:
                self.assertNotIn(code.lower(),out.casefold())
        self.assertEqual((await self.post("/stats",uid=42)).status,200)
        self.assertIn("Активных промокодов: 2",self.session.sent[-1].text)
        self.session.sent.clear()
        self.assertEqual((await self.callback("latest")).status,200)
        out = " ".join(m.text for m in self.session.sent if isinstance(m,SendMessage))
        self.assertIn("GENERAL",out)
        self.assertIn("ПЕРВЫЙЗАКАЗ",out)
        self.assertNotIn("Region-only",out)
        self.assertEqual((await self.callback("catalog:active:0")).status,200)
        buttons=[b.text for row in self.session.sent[-1].reply_markup.inline_keyboard for b in row]
        for hidden in ("Якитория","Лента","Додо Пицца","Яндекс Еда"):
            self.assertFalse(any(hidden in b for b in buttons))
            self.assertEqual((await self.callback("shopid:"+shop_key(hidden))).status,200)
            self.assertIn("пока нет актуальных предложений",self.session.sent[-1].text)
        # The existing active shop remains in catalog, but its local offer is absent.
        self.assertEqual((await self.post("/search Ситилинк",uid=91)).status,200)
        self.assertIn("ПЕРВЫЙЗАКАЗ",self.session.sent[-1].text)
        self.assertNotIn("выгода",self.session.sent[-1].text.casefold())
        raw=PromoDB(db_path=self.path,general_only=False)
        self.assertEqual(raw.count(),13)  # 5 initial rows + the eight newly hidden rows
        for promo_id in ids:
            self.assertEqual(raw.get_active_by_id(promo_id)["active"],1)
        store=SubscriptionDB(test_sqlite_path=str(Path(self.temp.name)/"region-subs.db"))
        store.init()
        service=make_notifications(store,self.db)
        key=subscription_key("Якитория")
        store.subscribe(77,key,"Якитория")
        self.assertEqual(await service.enqueue(ids[0],"Якитория","HOLIDAY",now_us()+100000),0)
        self.assertEqual(store.enqueue(ids[0],key,"HOLIDAY",now_us()+100000),1)
        before=len(self.session.sent)
        self.assertTrue(await service.process_one(self.bot))
        self.assertEqual(len(self.session.sent),before)
