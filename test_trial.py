"""Offline webhook integration tests; no real Telegram calls or codes."""
import asyncio
import tempfile
import unittest
from unittest.mock import patch
from pathlib import Path
from datetime import datetime, timezone
from aiogram import Bot
from aiogram.exceptions import TelegramBadRequest
from aiogram.client.session.base import BaseSession
from aiogram.methods import SendMessage, SendPhoto, AnswerCallbackQuery, EditMessageReplyMarkup, EditMessageText
from aiogram.types import Message, FSInputFile
from aiohttp.test_utils import TestClient, TestServer
from promo_db import PromoDB
from trial_bot import make_dispatcher, make_app, shop_key
from shop_catalog import ShopCatalog, STATIC_SHOPS, CATEGORY_LABELS

SECRET = "offline-test-secret_1234567890"

class FakeTelegram(BaseSession):
    def __init__(self):
        super().__init__()
        self.sent = []
        self.reject_photo = False
        self.photo_bytes = []
    async def close(self):
        pass
    async def make_request(self, bot, method, timeout=None):
        self.sent.append(method)
        if isinstance(method, SendPhoto):
            if self.reject_photo:
                raise TelegramBadRequest(method=method, message="test photo failure")
            if not isinstance(method.photo, FSInputFile):
                raise AssertionError("Expected a local welcome image")
            self.photo_bytes.append(b"".join([chunk async for chunk in method.photo.read(bot)]))
            return Message.model_validate({"message_id": 1001, "date": 1700000000,
                "chat": {"id": method.chat_id, "type": "private"},
                "photo": [{"file_id": "test", "file_unique_id": "test", "width": 640, "height": 360}]})
        if isinstance(method, SendMessage):
            return Message.model_validate({"message_id": 1000, "date": 1700000000,
                "chat": {"id": method.chat_id, "type": "private"}, "text": method.text})
        if isinstance(method, (AnswerCallbackQuery, EditMessageReplyMarkup, EditMessageText)):
            return True
        raise AssertionError(f"Unexpected Telegram call: {type(method).__name__}")
    async def stream_content(self, *args, **kwargs):
        raise AssertionError("Unexpected download")
        yield b""

class TrialTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.path = str(Path(self.temp.name) / "promos.db")
        self.db = PromoDB(db_path=self.path)
        self.session = FakeTelegram()
        self.bot = Bot("123456789:TEST_TOKEN_NOT_REAL", session=self.session)
        self.dp = make_dispatcher(self.db, {42})
        self.client = TestClient(TestServer(make_app(self.bot, self.dp, self.db, SECRET)))
        await self.client.start_server()
        self.n = 0

    async def asyncTearDown(self):
        await self.client.close()
        self.temp.cleanup()

    async def post(self, text, uid=42, secret=SECRET, chat_type="private"):
        self.n += 1
        data = {"update_id": self.n,
            "message": {"message_id": self.n, "date": 1700000000,
                "from": {"id": uid, "is_bot": False, "first_name": "Test"},
                "chat": {"id": uid, "type": chat_type}, "text": text}}
        if text.startswith("/"):
            data["message"]["entities"] = [{"type":"bot_command","offset":0,"length":len(text.split()[0])}]
        headers = {"X-Telegram-Bot-Api-Secret-Token": secret} if secret else {}
        return await self.client.post("/telegram", json=data, headers=headers)

    async def callback(self, data, uid=42):
        self.n += 1
        update = {"update_id": self.n, "callback_query": {
            "id": f"cb{self.n}", "from": {"id": uid, "is_bot": False, "first_name": "Test"},
            "chat_instance": "private", "data": data,
            "message": {"message_id": 1, "date": 1700000000,
                        "chat": {"id": uid, "type": "private"}, "text": "Меню"}}}
        return await self.client.post("/telegram", json=update,
                                      headers={"X-Telegram-Bot-Api-Secret-Token": SECRET})

    def buttons(self):
        return {b.callback_data: b.text for row in self.session.sent[-1].reply_markup.inline_keyboard for b in row}

    async def test_health_and_auth(self):
        self.assertEqual((await self.client.get("/healthz")).status, 200)
        self.assertEqual((await self.post("/start", secret="incorrect")).status, 401)
        self.assertEqual(len(self.session.sent), 0)
        self.assertEqual((await self.post("/start", uid=43)).status, 200)
        self.assertIn("Бесплатно для всех", self.session.sent[-1].text)
        self.assertNotIn("/add", self.session.sent[-1].text)
        n = len(self.session.sent)
        self.assertEqual((await self.post("/start", chat_type="group")).status, 200)
        self.assertEqual(len(self.session.sent), n)

    async def test_start_welcome_image_and_menu(self):
        for uid in (42, 43):
            self.session.sent.clear()
            self.assertEqual((await self.post("/start", uid=uid)).status, 200)
            self.assertEqual([type(m) for m in self.session.sent], [SendPhoto, SendMessage])
            self.assertTrue(self.session.photo_bytes[-1].startswith(b"\xff\xd8"))
            self.assertTrue(self.session.photo_bytes[-1].endswith(b"\xff\xd9"))
            menu = self.session.sent[-1]
            self.assertIn("Промокоды 24/7", menu.text)
            self.assertEqual("/add" in menu.text, uid == 42)
            self.assertIsNotNone(menu.reply_markup)

    async def test_start_photo_failure_falls_back_to_menu(self):
        self.session.reject_photo = True
        with self.assertLogs("trial_bot", level="WARNING"):
            self.assertEqual((await self.post("/start", uid=43)).status, 200)
        self.assertEqual([type(m) for m in self.session.sent], [SendPhoto, SendMessage])
        self.assertIn("Бесплатно для всех", self.session.sent[-1].text)
        self.assertIsNotNone(self.session.sent[-1].reply_markup)

    async def test_start_missing_image_falls_back_to_menu(self):
        missing = Path(self.temp.name) / "missing.jpg"
        with patch("trial_bot.WELCOME_IMAGE", missing):
            self.assertEqual((await self.post("/start", uid=43)).status, 200)
        self.assertEqual([type(m) for m in self.session.sent], [SendMessage])
        self.assertIsNotNone(self.session.sent[-1].reply_markup)

    async def test_menu_add_search_remove_and_persistence(self):
        self.assertEqual((await self.post("/start")).status, 200)
        self.assertIn("Промокоды 24/7", self.session.sent[-1].text)
        self.assertEqual((await self.post("/shops")).status, 200)
        self.assertIn("Выбери магазин", self.session.sent[-1].text)
        self.assertEqual((await self.post("/latest")).status, 200)
        self.assertIn("нет опубликованных", self.session.sent[-1].text)
        self.assertEqual((await self.post("/add Ozon | TESTCODE | 10% | Тест Смартфон | | 2000-01-01")).status, 200)
        self.assertEqual(self.db.count(), 0)
        self.assertEqual((await self.post("/add Ozon | TESTCODE | 10% | Тест Смартфон | https://example.com |")).status, 200)
        self.assertEqual(self.db.count(), 1)
        self.assertEqual((await self.post("/add Ozon | TESTCODE | 20% | Тест Смартфон | https://example.com |")).status, 200)
        self.assertEqual(self.db.count(), 1)
        self.assertEqual((await self.post("/search смартфон")).status, 200)
        self.assertIn("20%", self.session.sent[-1].text)
        self.assertEqual((await self.post("/latest")).status, 200)
        self.assertIn("TESTCODE", self.session.sent[-1].text)
        self.assertEqual((await self.post("/stats")).status, 200)
        self.assertIn("Активных промокодов: 1", self.session.sent[-1].text)
        # Re-open the promo-only database from another instance.
        reopened = PromoDB(db_path=self.path)
        reopened.init()
        self.assertEqual(reopened.count(), 1)
        with reopened.connect() as conn:
            tables = [r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")]
        self.assertNotIn("users", tables)
        self.assertEqual((await self.post("/remove Ozon | TESTCODE")).status, 200)
        self.assertEqual(self.db.count(), 0)

    async def test_public_read_and_owner_only_mutation(self):
        self.db.add("Ozon","TEST","1%","Test", "", None)
        self.assertEqual((await self.post("/latest", uid=43)).status, 200)
        self.assertIn("TEST", self.session.sent[-1].text)
        self.assertEqual(self.session.sent[-1].reply_markup.inline_keyboard[0][0].copy_text.text,"TEST")
        self.assertEqual((await self.post("/add Ozon | BAD | 90% | bad | |", uid=43)).status,200)
        self.assertIn("только владельцу",self.session.sent[-1].text)
        self.assertEqual(self.db.count(),1)
        self.assertEqual((await self.post("/remove Ozon | TEST", uid=43)).status,200)
        self.assertIn("только владельцу",self.session.sent[-1].text)
        self.assertEqual(self.db.count(),1)
        self.assertEqual((await self.post("/stats", uid=43)).status,200)
        self.assertIn("только владельцу",self.session.sent[-1].text)
        self.assertEqual((await self.post("/search test", uid=43)).status,200)
        self.assertIn("TEST", self.session.sent[-1].text)

    async def test_growing_catalog_and_pagination(self):
        for i in range(20):
            self.db.add(f"Магазин {i:02}","TEST","1%","Fixture","",None)
        await self.post("/shops",uid=77)
        self.assertIn("catalog:all:0", self.buttons())
        self.assertEqual((await self.callback("catalog:all:0",uid=77)).status,200)
        self.assertIn("catalog:all:1", self.buttons())
        self.assertEqual((await self.callback("catalog:all:1",uid=77)).status,200)
        self.assertIn("catalog:all:0", self.buttons())
        self.assertIn("catalog:home", self.buttons())
        self.assertEqual(len(self.db.shop_names()),20)

    async def test_catalog_categories_and_live_filter(self):
        self.db.add("Лента", "ACTIVE", "1%", "Fixture", "", "2099-12-31")
        self.db.add("озон", "ALIAS", "1%", "Fixture", "", None)
        self.db.add("Ситилинк", "EXPIRED", "1%", "Fixture", "", "2000-01-01")
        self.db.add("Wildberries", "REMOVED", "1%", "Fixture", "", None)
        self.db.deactivate("Wildberries", "REMOVED")
        self.db.add("Новый магазин", "CUSTOM", "1%", "Fixture", "", None)
        self.assertEqual((await self.post("/start", uid=43)).status,200)
        self.assertIn("Каталог регулярно пополняется.", self.session.sent[-1].text)
        self.assertIn("catalog:active:0", self.buttons())
        self.assertIn("catalog:market:0", self.buttons())
        self.assertGreaterEqual(len(STATIC_SHOPS),100)
        self.assertGreaterEqual(len(CATEGORY_LABELS),10)
        self.assertEqual((await self.callback("catalog:market:0",uid=43)).status,200)
        self.assertIn("Маркетплейсы", self.session.sent[-1].text)
        buttons=self.buttons()
        self.assertTrue(buttons[f"shopid:{shop_key('Ozon')}"].startswith("✅ "))
        self.assertFalse(buttons[f"shopid:{shop_key('Wildberries')}"].startswith("✅ "))
        self.assertNotIn(f"shopid:{shop_key('Лента')}", buttons)
        self.assertEqual((await self.callback("catalog:active:0",uid=43)).status,200)
        buttons=self.buttons()
        self.assertIn(f"shopid:{shop_key('Ozon')}",buttons)
        self.assertIn(f"shopid:{shop_key('Лента')}",buttons)
        self.assertIn(f"shopid:{shop_key('Новый магазин')}",buttons)
        self.assertNotIn(f"shopid:{shop_key('Ситилинк')}",buttons)
        self.assertNotIn(f"shopid:{shop_key('Wildberries')}",buttons)
        self.db.deactivate("Лента", "ACTIVE")
        self.assertEqual((await self.callback("catalog:active:0",uid=43)).status,200)
        self.assertNotIn(f"shopid:{shop_key('Лента')}",self.buttons())
        self.assertEqual((await self.callback("catalog:other:0",uid=43)).status,200)
        self.assertIn(f"shopid:{shop_key('Новый магазин')}",self.buttons())
        self.assertEqual((await self.callback("catalog:home",uid=43)).status,200)
        self.assertIn("catalog:search",self.buttons())

    async def test_catalog_empty_active_filter(self):
        self.assertEqual((await self.callback("catalog:active:0")).status,200)
        self.assertIn("Пока нет",self.session.sent[-1].text)
        self.assertIn("catalog:home",self.buttons())

    async def test_catalog_search_and_unknown(self):
        self.db.add("Wildberries", "ACTIVEWB", "1%", "Fixture", "", None)
        for query, shop in (("Вайлдберриз","Wildberries"), ("wb","Wildberries"),
                            ("Озон","Ozon"), ("Ozon","Ozon"), ("Citilink","Ситилинк"),
                            ("Лента","Лента"), ("lenta","Лента")):
            self.assertEqual((await self.post("/shops "+query)).status,200)
            self.assertIn(f"shopid:{shop_key(shop)}",self.buttons())
        self.assertEqual((await self.post("/shops zzyyxxnotashop")).status,200)
        self.assertIn("Магазин не найден",self.session.sent[-1].text)
        self.assertIn("catalog:home",self.buttons())
        self.assertEqual((await self.callback("catalog:search")).status,200)
        self.assertIn("/shops Озон",self.session.sent[-1].text)

    async def test_catalog_legacy_callbacks_and_alias_selection(self):
        self.db.add("Озон","ALIASCODE","1%","Fixture","",None)
        for data in (f"shopid:{shop_key('Ozon')}",f"shopid:{shop_key('Озон')}","shop:Ozon","shop:Озон"):
            self.assertEqual((await self.callback(data)).status,200)
            self.assertIn("ALIASCODE",self.session.sent[-1].text)
            self.assertIn("catalog:home",self.buttons())
        self.assertEqual((await self.callback("shops:1")).status,200)
        self.assertIn("Страница 2/", self.session.sent[-1].text)
        self.assertIn("catalog:home", self.buttons())
        self.assertEqual((await self.callback(f"shopid:{shop_key('Другие')}")).status,200)
        self.assertIn("пока нет", self.session.sent[-1].text)
        self.assertEqual((await self.callback("shopid:unknown")).status,200)
        self.assertIn("Магазин не найден",self.session.sent[-1].text)

    async def test_catalog_callback_keys_and_queue_shops(self):
        snapshot=ShopCatalog([])
        self.assertEqual(len(STATIC_SHOPS),len(snapshot.shops))
        names=("Bileter","Braun","COSMIX","INMYROOM","LM SHOP","MESOFORIA",
               "MOS-OAK","OneTwoTrip","Ozon","Wildberries","ВсеИнструменты.ру",
               "Диван.ру","Золотое Яблоко","Лента","МИФ.Курсы","Мастерхост",
               "Мир Кубиков","Мультифото","Островок","РИВ ГОШ","Ситилинк",
               "Спортмастер","Туту","Читай-город","Яндекс Афиша","Яндекс Путешествия")
        for name in names:
            self.assertIn(snapshot.resolve(name),snapshot.shops)
        self.assertEqual((await self.callback("catalog:all:0")).status,200)
        for callback_data in self.buttons():
            self.assertLessEqual(len(callback_data.encode()),64)

    async def test_public_rate_limit(self):
        for _ in range(6):
            await self.post("/latest",uid=88)
        n=len(self.session.sent)
        await self.post("/latest",uid=88)
        self.assertEqual(n,len(self.session.sent))
        await self.post("/latest",uid=89)
        self.assertEqual(n+1,len(self.session.sent))

    async def test_discovery_commands_admin_only(self):
        await self.post("/find", uid=43)
        self.assertIn("только владельцу",self.session.sent[-1].text)
        await self.post("/candidates", uid=43)
        self.assertIn("только владельцу",self.session.sent[-1].text)
        await self.post("/find",uid=42)
        self.assertIn("не подключён",self.session.sent[-1].text)
        await self.post("/candidates",uid=42)
        self.assertIn("нет актуальных кандидатов",self.session.sent[-1].text)

    async def test_shop_callback(self):
        self.db.add("Ozon","TEST","1%","Test", "", None)
        data = {"update_id": 999, "callback_query": {"id":"cb", "from":{"id":43,"is_bot":False,"first_name":"Test"},
                "chat_instance":"private", "data":f"shopid:{shop_key('Ozon')}", "message":{"message_id":1,"date":1700000000,"chat":{"id":43,"type":"private"},"text":"Меню"}}}
        r = await self.client.post("/telegram", json=data, headers={"X-Telegram-Bot-Api-Secret-Token":SECRET})
        self.assertEqual(r.status,200)
        self.assertIn("TEST", self.session.sent[-1].text)

    async def test_expired_db_filter(self):
        self.db.add("Ozon","EXPIRED","1%","Old", "", "2000-01-01")
        self.assertFalse(self.db.get())
        self.assertEqual(self.db.count(),0)

if __name__ == "__main__":
    unittest.main()
