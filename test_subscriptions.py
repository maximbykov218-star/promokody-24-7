"""Opt-in subscription and delivery tests through the local Telegram webhook."""
import asyncio
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from aiogram import Bot
from aiogram.exceptions import TelegramForbiddenError, TelegramNetworkError
from aiogram.methods import SendMessage
from aiohttp.test_utils import TestClient, TestServer
from test_trial import FakeTelegram, SECRET
from promo_db import PromoDB
from subscriptions import SubscriptionDB, production_store, now_us
from trial_bot import make_dispatcher, make_app, make_notifications, shop_key, subscription_key

class SubscriptionTelegram(FakeTelegram):
    def __init__(self):
        super().__init__()
        self.blocked = set()
        self.uncertain = set()

    async def make_request(self, bot, method, timeout=None):
        if isinstance(method, SendMessage) and method.text.startswith("🔔 Новый промокод"):
            if method.chat_id in self.blocked:
                raise TelegramForbiddenError(method=method, message="test bot blocked")
            if method.chat_id in self.uncertain:
                raise TelegramNetworkError(method=method, message="test ambiguous result")
        return await super().make_request(bot, method, timeout)

class SubscriptionTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        path = Path(self.temp.name)
        self.db = PromoDB(db_path=str(path/"promos.db"))
        self.store = SubscriptionDB(test_sqlite_path=str(path/"subscriptions.db"))
        self.store.init()
        self.notifications = make_notifications(self.store,self.db)
        self.session = SubscriptionTelegram()
        self.bot = Bot("123456789:TEST_TOKEN_NOT_REAL",session=self.session)
        self.dp = make_dispatcher(self.db,{42},notifications=self.notifications)
        # Drive delivery manually to deterministically exercise every queue event.
        self.client = TestClient(TestServer(make_app(self.bot,self.dp,self.db,SECRET)))
        await self.client.start_server()
        self.n = 0

    async def asyncTearDown(self):
        await self.client.close()
        self.temp.cleanup()

    async def post(self,text,uid=42):
        self.n += 1
        data = {"update_id":self.n,"message":{"message_id":self.n,"date":1700000000,
                "from":{"id":uid,"is_bot":False,"first_name":"Test"},
                "chat":{"id":uid,"type":"private"},"text":text}}
        if text.startswith("/"):
            data["message"]["entities"] = [{"type":"bot_command","offset":0,"length":len(text.split()[0])}]
        r = await self.client.post("/telegram",json=data,
                                   headers={"X-Telegram-Bot-Api-Secret-Token":SECRET})
        self.assertEqual(r.status,200)
        return r

    async def callback(self,key,uid=43):
        self.n += 1
        data={"update_id":self.n,"callback_query":{"id":f"cb{self.n}",
                "from":{"id":uid,"is_bot":False,"first_name":"Test"},
                "chat_instance":"private","data":key,
                "message":{"message_id":1,"date":1700000000,"chat":{"id":uid,"type":"private"},"text":"Меню"}}}
        r=await self.client.post("/telegram",json=data,headers={"X-Telegram-Bot-Api-Secret-Token":SECRET})
        self.assertEqual(r.status,200)
        return r

    async def add(self,shop,code):
        await self.post(f"/add {shop} | {code} | 10% | Fixture | | 2099-12-31")

    async def subscribe(self,shop,uid):
        await self.callback("subs:on:"+shop_key(shop),uid)

    async def drain(self):
        while await self.notifications.process_one(self.bot):
            pass

    def delivered(self):
        return [(m.chat_id,m.text) for m in self.session.sent if isinstance(m,SendMessage)
                and m.text.startswith("🔔 Новый промокод")]

    def rows(self,table):
        with self.store.connect() as conn:
            return self.store.execute(conn,"SELECT * FROM "+table).fetchall()

    async def test_shop_selection_requires_opt_in_and_separate_storage(self):
        await self.callback("shopid:"+shop_key("Ozon"),43)
        self.assertFalse(self.store.list(43))
        prompts=[m for m in self.session.sent if isinstance(m,SendMessage) and "соглашаешься" in m.text]
        self.assertEqual(len(prompts),1)
        self.assertIn("ID чата",prompts[0].text)
        await self.subscribe("Ozon",43)
        self.assertEqual([r["shop_name"] for r in self.store.list(43)],["Ozon"])
        await self.callback("subs:home",43)
        self.assertIn("Мои подписки: 1",self.session.sent[-1].text)
        with self.db.connect() as conn:
            tables=[r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")]
        self.assertNotIn("shop_subscriptions",tables)
        self.assertNotIn("subscription_outbox",tables)
        self.assertNotIn("users",tables)

    async def test_selective_new_codes_and_duplicate_prevention(self):
        await self.add("Ozon","OLD")
        await self.subscribe("Ozon",43)
        await self.subscribe("Лента",44)
        await self.subscribe("Ozon",45)
        await self.subscribe("Лента",45)
        await self.subscribe("Ozon",45)  # duplicate tap changes nothing
        await self.drain()
        self.assertEqual(self.delivered(),[])
        await self.add("Озон","NEW")
        await self.add("Лента","LNEW")
        await self.add("Wildberries","WBNEW")
        await self.add("Озон","NEW")
        await self.add("Ozon","new")  # old equivalent alias/case
        await self.add("Озон","OLD")  # old equivalent before subscription
        await self.drain()
        got=self.delivered()
        self.assertEqual(len(got),4)
        self.assertEqual({uid for uid,t in got if "<code>NEW</code>" in t},{43,45})
        self.assertEqual({uid for uid,t in got if "<code>LNEW</code>" in t},{44,45})
        self.assertFalse(any("WBNEW" in t or "OLD" in t for _,t in got))
        self.assertEqual(len(self.rows("subscription_outbox")),0)
        first = next(m for m in self.session.sent if isinstance(m,SendMessage)
                     and m.text.startswith("🔔 Новый промокод"))
        buttons = {b.callback_data for row in first.reply_markup.inline_keyboard for b in row}
        self.assertIn("subs:home",buttons)
        self.assertTrue(any(x and x.startswith("subs:off:") for x in buttons))

    async def test_unsubscribe_specific_and_all_removes_recipient_records(self):
        await self.subscribe("Ozon",43)
        await self.subscribe("Лента",43)
        await self.add("Ozon","PENDING")
        await self.callback("subs:off:"+subscription_key("Ozon"),43)
        await self.drain()
        self.assertEqual(self.delivered(),[])
        self.assertEqual([r["shop_name"] for r in self.store.list(43)],["Лента"])
        await self.add("Лента","BEFORE_CLEAR")
        await self.callback("subs:clear",43)
        self.assertFalse(self.store.list(43))
        self.assertFalse(self.rows("shop_subscriptions"))
        self.assertFalse(self.rows("subscription_outbox"))
        await self.drain()
        self.assertEqual(self.delivered(),[])
        await self.subscribe("Ozon",43)
        await self.drain()
        self.assertEqual(self.delivered(),[])
        await self.add("Ozon","PENDING")
        await self.drain()
        self.assertEqual(self.delivered(),[])
        await self.add("Ozon","AFTER")
        await self.drain()
        self.assertEqual(len(self.delivered()),1)
        self.assertIn("AFTER",self.delivered()[0][1])

    async def test_removed_expired_no_recipient_and_blocked(self):
        await self.add("Ozon","NOBODY")
        self.assertFalse(self.rows("subscription_outbox"))
        await self.subscribe("Ozon",43)
        await self.subscribe("Лента",43)
        await self.add("Ozon","HIDE")
        await self.post("/remove Ozon | HIDE")
        await self.add("Ozon","EXPIRE")
        # Simulate the passage of time without changing production logic.
        with patch("promo_db.today",return_value="2100-01-01"):
            await self.drain()
        self.assertEqual(self.delivered(),[])
        self.session.blocked.add(43)
        await self.add("Ozon","BLOCK")
        await self.add("Лента","BLOCK_LENTA")
        await self.drain()
        self.assertFalse(self.store.list(43))
        self.assertFalse(self.rows("subscription_outbox"))
        self.assertFalse(self.delivered())

    async def test_uncertain_delivery_is_not_repeated(self):
        await self.subscribe("Ozon",43)
        self.session.uncertain.add(43)
        await self.add("Ozon","UNCERTAIN")
        with self.assertLogs("subscriptions",level="WARNING"):
            await self.drain()
        self.session.uncertain.clear()
        await self.add("Ozon","UNCERTAIN")
        await self.drain()
        self.assertFalse(self.delivered())
        self.assertTrue(self.store.list(43))
        self.assertFalse(self.rows("subscription_outbox"))

    async def test_worker_starts_and_delivers_pending_after_restart(self):
        await self.subscribe("Ozon",43)
        await self.add("Ozon","WORKER")
        fresh_session = SubscriptionTelegram()
        fresh_bot = Bot("123456789:TEST_TOKEN_NOT_REAL",session=fresh_session)
        service = make_notifications(self.store,self.db)
        dp = make_dispatcher(self.db,{42},notifications=service)
        client = TestClient(TestServer(make_app(fresh_bot,dp,self.db,SECRET,notifications=service)))
        await client.start_server()
        try:
            async def wait_for_send():
                while not any(isinstance(m,SendMessage) and "WORKER" in m.text for m in fresh_session.sent):
                    await asyncio.sleep(.02)
            await asyncio.wait_for(wait_for_send(),timeout=3)
            self.assertFalse(self.rows("subscription_outbox"))
        finally:
            await client.close()

    async def test_auto_subscriptions_are_hidden_rejected_and_not_delivered(self):
        await self.callback("subs:on:"+shop_key("Exist"),43)
        self.assertFalse(self.store.list(43))
        self.assertFalse(await self.notifications.subscribe(43,subscription_key("Exist"),"Exist"))
        key=subscription_key("Exist")
        await asyncio.to_thread(self.store.subscribe,43,key,"Exist")
        promo=self.db.add("Exist","OLDAUTO","1%","Fixture","",None)
        self.assertEqual(await self.notifications.enqueue(promo,"Exist","OLDAUTO",now_us()),0)
        await asyncio.to_thread(self.store.enqueue,promo,key,"OLDAUTO",now_us())
        await self.callback("subs:home",43)
        self.assertNotIn("Exist",self.session.sent[-1].text)
        self.assertIn("Пока подписок нет",self.session.sent[-1].text)
        await self.drain()
        self.assertFalse(self.delivered())
        await self.callback("subs:clear",43)
        self.assertFalse(self.store.list(43))

    async def test_removed_shop_cannot_subscribe_and_old_queue_cannot_send(self):
        await self.callback("subs:on:"+shop_key("Braun"),43)
        self.assertFalse(self.store.list(43))
        # Simulate previously queued rows from a hypothetical old enabled version.
        key=subscription_key("Braun")
        await asyncio.to_thread(self.store.subscribe,43,key,"Braun")
        promo=self.db.add("Braun","OLDUNLISTED","1%","Fixture","",None)
        event_at=now_us()
        await asyncio.to_thread(self.store.enqueue,promo,key,"OLDUNLISTED",event_at)
        self.assertTrue(self.rows("subscription_outbox"))
        await self.drain()
        self.assertFalse(self.delivered())
        self.assertFalse(self.rows("subscription_outbox"))

    async def test_consent_timestamp_prevents_late_subscriber(self):
        publication = now_us()
        await self.subscribe("Ozon",43)
        new_id = self.db.add("Ozon","RACE","1%","Fixture","",None)
        await self.notifications.enqueue(new_id,"Ozon","RACE",publication)
        self.assertFalse(self.rows("subscription_outbox"))

class SubscriptionDisabledTest(unittest.IsolatedAsyncioTestCase):
    async def test_disabled_menu_and_callbacks_do_not_create_subscriber_storage(self):
        with tempfile.TemporaryDirectory() as t:
            path=Path(t)
            db=PromoDB(db_path=str(path/"promos.db"))
            session=FakeTelegram()
            bot=Bot("123456789:TEST_TOKEN_NOT_REAL",session=session)
            dp=make_dispatcher(db,{42})
            client=TestClient(TestServer(make_app(bot,dp,db,SECRET)))
            await client.start_server()
            try:
                for idx, key in enumerate(("subs:home","subs:on:"+shop_key("Ozon"),"subs:clear"),1):
                    data={"update_id":idx,"callback_query":{"id":f"cb{idx}",
                          "from":{"id":43,"is_bot":False,"first_name":"Test"},"chat_instance":"private",
                          "data":key,"message":{"message_id":1,"date":1700000000,
                          "chat":{"id":43,"type":"private"},"text":"Меню"}}}
                    r=await client.post("/telegram",json=data,
                            headers={"X-Telegram-Bot-Api-Secret-Token":SECRET})
                    self.assertEqual(r.status,200)
                    self.assertIn("Уведомления пока не активированы",session.sent[-1].text)
                self.assertEqual([x.name for x in path.iterdir()],["promos.db"])
            finally:
                await client.close()

    def test_production_config_is_fail_closed(self):
        promo="postgresql://test:test@promo.invalid/promos"
        self.assertIsNone(production_store("0","",promo))
        self.assertIsNone(production_store("false","",promo))
        with self.assertRaises(ValueError):
            production_store("1","",promo)
        with self.assertRaises(ValueError):
            production_store("1",promo,promo)
        with self.assertRaises(ValueError):
            production_store("1","postgresql://a:b@promo.invalid/other",promo)
        with self.assertRaises(ValueError):
            production_store("1","sqlite:///local.db",promo)
        store=production_store("1","postgresql://a:b@subscriptions.invalid/other",promo)
        self.assertEqual(store.url,"postgresql://a:b@subscriptions.invalid/other")
        self.assertIsNone(store.path)

if __name__=="__main__":
    unittest.main()
