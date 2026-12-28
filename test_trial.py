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
from aiogram.types import Message, FSInputFile, BufferedInputFile
from aiohttp.test_utils import TestClient, TestServer
from promo_db import PromoDB
from trial_bot import make_dispatcher, make_app, shop_key
from shop_catalog import ShopCatalog, STATIC_SHOPS, CATEGORY_LABELS
from shop_visuals import icon, header_image, SHOP_ICONS

SECRET = "offline-test-secret_1234567890"

class FakeTelegram(BaseSession):
    def __init__(self):
        super().__init__()
        self.sent = []
        self.reject_photo = False
        self.expire_callbacks = False
        self.photo_bytes = []
    async def close(self):
        pass
    async def make_request(self, bot, method, timeout=None):
        self.sent.append(method)
        if isinstance(method, SendPhoto):
            if self.reject_photo:
                raise TelegramBadRequest(method=method, message="test photo failure")
            if not isinstance(method.photo, (FSInputFile, BufferedInputFile)):
                raise AssertionError("Expected a local welcome image")
            self.photo_bytes.append(b"".join([chunk async for chunk in method.photo.read(bot)]))
            return Message.model_validate({"message_id": 1001, "date": 1700000000,
                "chat": {"id": method.chat_id, "type": "private"},
                "photo": [{"file_id": "test", "file_unique_id": "test", "width": 640, "height": 360}]})
        if isinstance(method, SendMessage):
            return Message.model_validate({"message_id": 1000, "date": 1700000000,
                "chat": {"id": method.chat_id, "type": "private"}, "text": method.text})
        if isinstance(method, AnswerCallbackQuery) and self.expire_callbacks:
            raise TelegramBadRequest(method=method, message="query is too old and response timeout expired or query ID is invalid")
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

    async def test_expired_callback_ack_still_opens_menu_and_shop(self):
        self.session.expire_callbacks = True
        self.assertEqual((await self.callback("catalog:all:0", uid=43)).status, 200)
        self.assertIsInstance(self.session.sent[-1], EditMessageText)
        self.assertIn("Все магазины", self.session.sent[-1].text)
        self.assertEqual((await self.callback("shopid:" + shop_key("Pizza Mia"), uid=43)).status, 200)
        self.assertIsInstance(self.session.sent[-1], SendMessage)
        self.assertIn("Pizza Mia", self.session.sent[-1].text)
        self.assertEqual((await self.callback("latest", uid=43)).status, 200)
        self.assertIsInstance(self.session.sent[-1], SendMessage)

    async def test_free_shop_artwork_and_accessible_buttons(self):
        self.assertEqual(set(SHOP_ICONS), {s.name for s in STATIC_SHOPS})
        for shop in STATIC_SHOPS:
            self.assertTrue(header_image(shop.name).startswith(b"\xff\xd8"))
        self.db.add("Pizza Mia", "TESTPIZZA", "10%", "Fixture", "", None)
        self.assertEqual((await self.callback("catalog:active:0")).status, 200)
        self.assertEqual(self.buttons()[f"shopid:{shop_key('Pizza Mia')}"], "🍕 Pizza Mia ✅")
        self.assertEqual((await self.callback("shopid:" + shop_key("Pizza Mia"))).status, 200)
        self.assertIsInstance(self.session.sent[-2], SendPhoto)
        self.assertIsInstance(self.session.sent[-1], SendMessage)
        self.assertIn("TESTPIZZA", self.session.sent[-1].text)
        self.assertEqual(self.session.sent[-1].reply_markup.inline_keyboard[0][0].copy_text.text, "TESTPIZZA")
        self.session.reject_photo = True
        self.assertEqual((await self.callback("shopid:" + shop_key("Pizza Mia"))).status, 200)
        self.assertIn("TESTPIZZA", self.session.sent[-1].text)
        self.assertEqual((await self.callback("catalog:food:1")).status, 200)
        self.assertEqual(self.buttons()[f"shopid:{shop_key('Pizza Mia')}"], "🍕 Pizza Mia ✅")

    async def test_vk_music_in_digital_catalog(self):
        self.assertIn("VK Музыка", ShopCatalog([]).names("digital"))
        self.assertEqual((await self.callback("catalog:digital:0", uid=76)).status, 200)
        self.assertEqual(self.buttons()[f"shopid:{shop_key('VK Музыка')}"], "🎧 VK Музыка")
        for alias in ("ВК Музыка", "VK Music"):
            self.assertEqual((await self.post("/shops " + alias, uid=76)).status, 200)
            self.assertIn(f"shopid:{shop_key('VK Музыка')}", self.buttons())
        self.assertEqual((await self.callback(f"shopid:{shop_key('VK Музыка')}", uid=76)).status, 200)
        self.assertIn("пока нет актуальных предложений", self.session.sent[-1].text)

    async def test_yandex_music_is_separate_from_plus(self):
        # Both removed services stay distinct from VK Music and cannot leak old offers.
        self.db.add("Яндекс Плюс", "PLUSOLD", "1%", "Fixture", "", None)
        self.db.add("Яндекс Музыка", "MUSICOLD", "1%", "Fixture", "", None)
        snapshot = ShopCatalog(self.db.shop_names())
        self.assertEqual(snapshot.names("digital"), ["VK Музыка"])
        self.assertFalse(snapshot.is_active("Яндекс Плюс"))
        self.assertFalse(snapshot.is_active("Яндекс Музыка"))
        self.assertIsNone(snapshot.resolve("Яндекс подписка"))
        self.assertEqual(snapshot.find("подписка"), [])
        self.assertEqual((await self.post("/shops Yandex Music", uid=76)).status, 200)
        self.assertIn("Магазин не найден", self.session.sent[-1].text)
        self.assertEqual((await self.callback("catalog:digital:0", uid=76)).status, 200)
        self.assertEqual(self.buttons()[f"shopid:{shop_key('VK Музыка')}"], "🎧 VK Музыка")
        self.assertEqual((await self.post("/search MUSICOLD", uid=76)).status,200)
        self.assertIn("Ничего не найдено", self.session.sent[-1].text)
        self.assertEqual(self.db.count(),2)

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

    async def test_optional_product_price_example_and_legacy_add(self):
        from promo_db import today
        self.assertEqual((await self.post("/add Ozon | BASIC | 10% | Без цены | |")).status,200)
        ordinary=self.db.get(shop="Ozon")[0]
        self.assertEqual(ordinary["description"],"Без цены")
        self.assertEqual((await self.post(
            f"/add Ozon | PRICE | 25% | Проверенные условия | | | Товар <А> | 1299,90 | 999.90 | {today()} | https://example.com/product?a=1&b=2"
        )).status,200)
        self.assertEqual(self.db.count(),2)
        card=self.db.get(shop="Ozon")[0]
        self.assertIn("Пример расчёта на",card["description"])
        self.assertIn("Цена без кода: 1 299,90 ₽",card["description"])
        self.assertIn("Цена с кодом (расчётно): 999,90 ₽",card["description"])
        self.assertIn("Экономия: 300,00 ₽",card["description"])
        self.assertIn("Фактическое списание проверь в корзине",card["description"])
        self.assertEqual((await self.post("/search PRICE",uid=43)).status,200)
        text=self.session.sent[-1].text
        self.assertIn("Товар &lt;А&gt;",text)
        self.assertIn("https://example.com/product?a=1&amp;b=2",text)
        self.assertIn("Экономия: 300,00 ₽",text)
        self.assertEqual((await self.post("/search BASIC",uid=43)).status,200)
        self.assertNotIn("Пример расчёта", self.session.sent[-1].text)
        self.assertEqual((await self.post(
            f"/add Лента | ZERO | 100% | Условия | | | Товар | 50 | 0 | {today()} | https://example.com/item"
        )).status,200)
        self.assertIn("Экономия: 50,00 ₽",self.db.get(shop="Лента")[0]["description"])

    async def test_price_example_rejects_bad_data(self):
        from promo_db import today
        valid=["Товар","100","90",today(),"https://example.com/item"]
        invalid=(
            (0,""), (1,"0"), (1,"-100"), (1,"NaN"),(1,"Infinity"),(1,"1e3"),(1,"100.001"),
            (2,"-1"),(2,"101"),(2,"NaN"),(2,"90.123"),
            (3,"2099-12-31"),(3,"bad-date"),(3,"2026-2-1"),
            (4,"http://example.com/item"),(4,"https://user:pass@example.com/item"),
            (4,"https://localhost/item"),(4,"")
        )
        for i,(field,replacement) in enumerate(invalid):
            fields=list(valid)
            fields[field]=replacement
            text=f"/add Ozon | INVALID{i} | 10% | Условия | | | "+" | ".join(fields)
            self.assertEqual((await self.post(text)).status,200)
            self.assertNotIn("Код сохранён",self.session.sent[-1].text)
        self.assertEqual(self.db.count(),0)
        self.assertEqual((await self.post("/add Ozon | SHORT | 10% | Условия | | | Товар")).status,200)
        self.assertIn("пять полей",self.session.sent[-1].text)
        self.assertEqual(self.db.count(),0)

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

    async def test_full_catalog_and_legacy_page_buttons(self):
        for i in range(20):
            self.db.add(f"Магазин {i:02}","TEST","1%","Fixture","",None)
        await self.post("/shops",uid=77)
        self.assertIn("catalog:all:0", self.buttons())
        self.assertEqual((await self.callback("catalog:all:0",uid=77)).status,200)
        expected = {f"shopid:{shop_key(name)}" for name in ShopCatalog([]).names("all")}
        self.assertEqual(len(expected), 35)
        self.assertEqual({key for key in self.buttons() if key.startswith("shopid:")}, expected)
        self.assertNotIn("catalog:all:1", self.buttons())
        self.assertNotIn("Страница", self.session.sent[-1].text)
        self.assertEqual((await self.callback("catalog:all:1",uid=77)).status,200)
        self.assertEqual({key for key in self.buttons() if key.startswith("shopid:")}, expected)
        self.assertNotIn("catalog:all:0", self.buttons())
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
        self.assertEqual(len(STATIC_SHOPS),35)
        self.assertEqual(len(CATEGORY_LABELS),8)
        self.assertEqual((await self.callback("catalog:market:0",uid=43)).status,200)
        self.assertIn("Маркетплейсы", self.session.sent[-1].text)
        buttons=self.buttons()
        self.assertEqual(buttons[f"shopid:{shop_key('Ozon')}"], "📦 Ozon ✅")
        self.assertEqual(buttons[f"shopid:{shop_key('Wildberries')}"], "🛍 Wildberries")
        self.assertNotIn(f"shopid:{shop_key('Лента')}", buttons)
        self.assertEqual((await self.callback("catalog:active:0",uid=43)).status,200)
        buttons=self.buttons()
        self.assertIn(f"shopid:{shop_key('Ozon')}",buttons)
        self.assertIn(f"shopid:{shop_key('Лента')}",buttons)
        self.assertNotIn(f"shopid:{shop_key('Новый магазин')}",buttons)
        self.assertNotIn(f"shopid:{shop_key('Ситилинк')}",buttons)
        self.assertNotIn(f"shopid:{shop_key('Wildberries')}",buttons)
        self.db.deactivate("Лента", "ACTIVE")
        self.assertEqual((await self.callback("catalog:active:0",uid=43)).status,200)
        self.assertNotIn(f"shopid:{shop_key('Лента')}",self.buttons())
        self.assertEqual((await self.callback("catalog:other:0",uid=43)).status,200)
        self.assertIn("раздел убран",self.session.sent[-1].text)
        self.assertNotIn(f"shopid:{shop_key('Новый магазин')}",self.buttons())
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
        self.assertIn("Все магазины — 35.", self.session.sent[-1].text)
        self.assertIn("catalog:home", self.buttons())
        self.assertEqual((await self.callback(f"shopid:{shop_key('Другие')}")).status,200)
        self.assertIn("Магазин убран", self.session.sent[-1].text)
        self.assertEqual((await self.callback("shopid:unknown")).status,200)
        self.assertIn("Магазин убран",self.session.sent[-1].text)

    async def test_catalog_exact_allowlist_and_callback_keys(self):
        snapshot=ShopCatalog(["Bileter", "Новый магазин", "Лента"])
        names=("Ozon","Wildberries",
               "Лента","Магнит","Пятёрочка","Перекрёсток","Ашан","METRO",
               "Самокат","Купер","Яндекс Еда","Яндекс Лавка","Додо Пицца",
               "Бургер Кинг","Pizza Mia","Суши Wok","Суши Мастер","Тануки","Якитория","Ёбидоёби",
               "М.Видео","Эльдорадо","DNS","Ситилинк","Детский мир","Спортмастер",
               "Яндекс Go","Делимобиль","Яндекс Go Самокаты","ЛУКОЙЛ","Газпромнефть",
               "КАРО","Киномакс","Синема Парк и Формула Кино","VK Музыка")
        self.assertEqual(list(snapshot.shops),list(names))
        self.assertEqual(len(STATIC_SHOPS),35)
        self.assertEqual(len(CATEGORY_LABELS),8)
        self.assertEqual(snapshot.active_db_names(),["Лента"])
        self.assertEqual(snapshot.count_active(),1)
        for page in range(3):
            self.assertEqual((await self.callback(f"catalog:all:{page}")).status,200)
            for callback_data in self.buttons():
                self.assertLessEqual(len(callback_data.encode()),64)
        self.assertNotIn("catalog:all:3",self.buttons())

    async def test_hidden_promos_excluded_before_limit_and_all_legacy_paths(self):
        self.db.add("Ozon","VISIBLE","1%","matching fixture","",None)
        self.db.add("Хофф","OLDHOFF","1%","matching fixture","",None)
        self.db.add("Autodoc","OLDAUTO","1%","matching fixture","",None)
        self.db.add("Литрес","OLDBOOK","1%","matching fixture","",None)
        for i in range(15):
            self.db.add("Braun",f"HIDDEN{i}","1%","matching fixture","",None)
        self.assertEqual(self.db.count(),19)
        for path in ("/latest","/search matching"):
            self.session.sent.clear()
            self.assertEqual((await self.post(path)).status,200)
            texts=" ".join(m.text for m in self.session.sent if isinstance(m,SendMessage))
            self.assertIn("VISIBLE",texts)
            self.assertNotIn("OLDHOFF",texts)
            self.assertNotIn("OLDBOOK",texts)
            self.assertNotIn("HIDDEN",texts)
            self.assertNotIn("OLDAUTO",texts)
        self.session.sent.clear()
        self.assertEqual((await self.callback("latest")).status,200)
        texts=" ".join(m.text for m in self.session.sent if isinstance(m,SendMessage))
        self.assertIn("VISIBLE",texts)
        self.assertNotIn("HIDDEN",texts)
        for data in ("shop:Braun", f"shopid:{shop_key('Braun')}", "catalog:gifts:0",
                     "catalog:auto:0", f"shopid:{shop_key('Autodoc')}", "shop:Автодок"):
            self.session.sent.clear()
            self.assertEqual((await self.callback(data)).status,200)
            text=" ".join(getattr(m,"text","") or "" for m in self.session.sent)
            self.assertIn("убран",text)
            self.assertNotIn("HIDDEN",text)
        for data,code in ((f"shopid:{shop_key('Хофф')}","OLDHOFF"),
                          (f"shopid:{shop_key('Литрес')}","OLDBOOK")):
            self.assertEqual((await self.callback(data)).status,200)
            self.assertIn("Магазин убран",self.session.sent[-1].text)
            self.assertNotIn(code,self.session.sent[-1].text)
        self.assertEqual((await self.post("/search Braun")).status,200)
        self.assertIn("Ничего не найдено",self.session.sent[-1].text)
        self.assertEqual((await self.post("/shops Braun")).status,200)
        self.assertIn("Магазин не найден",self.session.sent[-1].text)
        self.assertEqual((await self.post("/search Hoff")).status,200)
        self.assertIn("Ничего не найдено",self.session.sent[-1].text)
        self.assertEqual(self.db.count(),19)

    async def test_mobility_catalog_aliases_and_public_promos(self):
        names = ("Яндекс Go","Делимобиль","Яндекс Go Самокаты","ЛУКОЙЛ","Газпромнефть")
        self.assertEqual((await self.post("/start",uid=77)).status,200)
        self.assertIn("catalog:mobility:0",self.buttons())
        self.assertEqual((await self.callback("catalog:mobility:0",uid=77)).status,200)
        self.assertIn("Транспорт и АЗС",self.session.sent[-1].text)
        for shop in names:
            self.assertIn(f"shopid:{shop_key(shop)}",self.buttons())
        for shop in ("Максим","Ситимобил","Яндекс Драйв","Ситидрайв","BelkaCar"):
            self.assertNotIn(f"shopid:{shop_key(shop)}",self.buttons())
        for i, (alias, shop) in enumerate((("Яндекс Такси","Яндекс Go"),("Yandex Go","Яндекс Go"),
                            ("Delimobil","Делимобиль"),("Делемобиль","Делимобиль"))):
            self.assertEqual((await self.post("/shops "+alias,uid=100+i)).status,200)
            self.assertIn(f"shopid:{shop_key(shop)}",self.buttons())
        for i, alias in enumerate(("Такси Максим","Citymobil","Yandex Drive","Citydrive","БелкаКар")):
            self.assertEqual((await self.post("/shops "+alias,uid=110+i)).status,200)
            self.assertIn("Магазин не найден",self.session.sent[-1].text)
        self.assertEqual((await self.post("/add Yandex Go | RIDE | 10% | Fixture | |")).status,200)
        self.assertIn("Код сохранён",self.session.sent[-1].text)
        self.assertEqual((await self.callback("catalog:active:0",uid=77)).status,200)
        self.assertIn(f"shopid:{shop_key('Яндекс Go')}",self.buttons())
        self.assertEqual((await self.callback("shop:Яндекс Такси",uid=77)).status,200)
        self.assertIn("RIDE",self.session.sent[-1].text)
        self.assertEqual((await self.post("/search Яндекс Go",uid=77)).status,200)
        self.assertIn("RIDE",self.session.sent[-1].text)

    async def test_fuel_stations_are_distinct_and_in_all_stores(self):
        names = ("ЛУКОЙЛ", "Газпромнефть")
        self.assertEqual((await self.callback("catalog:all:0",uid=77)).status,200)
        for name in names:
            self.assertEqual(self.buttons()[f"shopid:{shop_key(name)}"], f"⛽ {name}")
        for i, (alias, name) in enumerate((("АЗС Лукойл","ЛУКОЙЛ"),("Газпром нефть","Газпромнефть"))):
            self.assertEqual((await self.post("/shops "+alias,uid=100+i)).status,200)
            self.assertIn(f"shopid:{shop_key(name)}",self.buttons())
            self.assertEqual((await self.callback(f"shopid:{shop_key(name)}",uid=100+i)).status,200)
            self.assertIn("пока нет актуальных предложений",self.session.sent[-1].text)
        self.db.add("АЗС Газпром","GAS_FIXTURE","1%","Fixture","",None)
        catalog=ShopCatalog(self.db.shop_names())
        self.assertIsNone(catalog.resolve("Газпром"))
        self.assertFalse(catalog.is_active("Газпром"))
        self.assertFalse(catalog.is_active("Газпромнефть"))
        self.assertFalse(catalog.is_active("ЛУКОЙЛ"))

    async def test_scooter_rental_is_separate_from_taxi_and_grocery(self):
        names = ("Яндекс Go Самокаты",)
        catalog = ShopCatalog(["Яндекс Go","Самокат"])
        self.assertEqual(catalog.resolve("Яндекс Go"),"Яндекс Go")
        self.assertEqual(catalog.resolve("Самокат"),"Самокат")
        self.assertEqual(catalog.resolve("Яндекс Самокаты"),"Яндекс Go Самокаты")
        self.assertFalse(catalog.is_active("Яндекс Go Самокаты"))
        self.assertEqual((await self.callback("catalog:mobility:0",uid=77)).status,200)
        for shop in names:
            self.assertEqual(self.buttons()[f"shopid:{shop_key(shop)}"],"🛴 "+shop)
        self.assertEqual(self.buttons()[f"shopid:{shop_key('Яндекс Go')}"],"🚕 Яндекс Go")
        for hidden in ("Whoosh","МТС Юрент"):
            self.assertNotIn(f"shopid:{shop_key(hidden)}",self.buttons())
        aliases = (("Яндекс Самокаты","Яндекс Go Самокаты"),
                   ("Самокаты в Яндекс Go","Яндекс Go Самокаты"),
                   ("Yandex Go Scooters","Яндекс Go Самокаты"))
        for i,(query,shop) in enumerate(aliases):
            self.assertEqual((await self.post("/shops "+query,uid=100+i)).status,200)
            self.assertIn(f"shopid:{shop_key(shop)}",self.buttons())
        for i,excluded in enumerate(("Вуш","Юрент","MTS Urent")):
            self.assertEqual((await self.post("/shops "+excluded,uid=110+i)).status,200)
            self.assertIn("Магазин не найден",self.session.sent[-1].text)
        for alias,code in (("Yandex Go","CAB"),("Яндекс Самокаты","SCOOTER"),("Самокат","GROCERY")):
            self.assertEqual((await self.post(f"/add {alias} | {code} | 10% | Fixture | |")).status,200)
            self.assertIn("Код сохранён", self.session.sent[-1].text)
        for hidden,code in (("Вуш","WHOOSH"),("Юрент","URENT")):
            self.db.add(hidden,code,"10%","Fixture","",None)
            self.assertEqual((await self.post(f"/add {hidden} | NEW | 10% | Fixture | |")).status,200)
            self.assertIn("не входит в разрешённый список",self.session.sent[-1].text)
        for i,(name,code) in enumerate(zip(names,("SCOOTER",))):
            self.assertEqual((await self.callback(f"shopid:{shop_key(name)}",uid=120+i)).status,200)
            self.assertIsInstance(self.session.sent[-2],SendPhoto)
            self.assertEqual(self.session.photo_bytes[-1],header_image(name))
            self.assertIn(code,self.session.sent[-1].text)
            self.assertNotIn("CAB",self.session.sent[-1].text)
            self.assertNotIn("GROCERY",self.session.sent[-1].text)
        self.assertEqual((await self.post("/search Яндекс Go",uid=77)).status,200)
        self.assertIn("CAB",self.session.sent[-1].text)
        self.assertNotIn("SCOOTER",self.session.sent[-1].text)
        self.assertEqual((await self.post("/search Яндекс Самокаты",uid=77)).status,200)
        self.assertIn("SCOOTER",self.session.sent[-1].text)
        self.assertNotIn("CAB",self.session.sent[-1].text)
        self.assertEqual((await self.post("/search Самокат",uid=77)).status,200)
        self.assertIn("GROCERY",self.session.sent[-1].text)
        self.assertNotIn("SCOOTER",self.session.sent[-1].text)
        self.assertEqual((await self.post("/search WHOOSH",uid=125)).status,200)
        self.assertIn("Ничего не найдено",self.session.sent[-1].text)

    async def test_restaurants_and_cinemas_aliases_full_list_and_promos(self):
        restaurants = ("Бургер Кинг","Pizza Mia","Суши Wok",
                       "Суши Мастер","Тануки","Якитория","Ёбидоёби")
        cinemas = ("КАРО","Киномакс","Синема Парк и Формула Кино")
        self.assertEqual((await self.post("/start",uid=77)).status,200)
        self.assertIn("catalog:cinema:0",self.buttons())
        self.assertEqual((await self.callback("catalog:food:0",uid=77)).status,200)
        self.assertNotIn("catalog:food:1",self.buttons())
        food_buttons = dict(self.buttons())
        self.assertIn(f"shopid:{shop_key('Ёбидоёби')}", food_buttons)
        self.assertEqual((await self.callback("catalog:food:1",uid=77)).status,200)
        self.assertEqual(dict(self.buttons()), food_buttons)
        for shop in restaurants:
            self.assertIn(f"shopid:{shop_key(shop)}",food_buttons)
        self.assertEqual((await self.callback("catalog:cinema:0",uid=77)).status,200)
        self.assertIn("Кинотеатры",self.session.sent[-1].text)
        for shop in cinemas:
            self.assertIn(f"shopid:{shop_key(shop)}",self.buttons())
        aliases = (("Burger King","Бургер Кинг"),("БК","Бургер Кинг"),
                   ("Ебидоеби","Ёбидоёби"),("Yobidoyobi","Ёбидоёби"),("Пицца Миа","Pizza Mia"),
                   ("Пица Миа","Pizza Mia"),("Пиццамия","Pizza Mia"),
                   ("Суши Вок","Суши Wok"),("Sushi Wok","Суши Wok"),
                   ("Sushi Master","Суши Мастер"),("TanukiFamily","Тануки"),
                   ("Yakitoriya","Якитория"),("Karo","КАРО"),("Каро Фильм","КАРО"),
                   ("Kinomax","Киномакс"),("Синема Парк","Синема Парк и Формула Кино"),
                   ("Формула Кино","Синема Парк и Формула Кино"),
                   ("Кинотеатр.Ру","Синема Парк и Формула Кино"))
        for i,(alias,shop) in enumerate(aliases):
            self.assertEqual((await self.post("/shops "+alias,uid=100+i)).status,200)
            self.assertIn(f"shopid:{shop_key(shop)}",self.buttons())
        for alias,code,canonical in (("Пица Миа","MEAL","Pizza Mia"),("Формула Кино","MOVIE","Синема Парк и Формула Кино"),("Ебидоеби","SUSHI","Ёбидоёби")):
            self.assertEqual((await self.post(f"/add {alias} | {code} | 10% | Fixture | |")).status,200)
            self.assertIn("Код сохранён",self.session.sent[-1].text)
            self.assertEqual((await self.callback(f"shopid:{shop_key(canonical)}",uid=80)).status,200)
            self.assertIn(code,self.session.sent[-1].text)
            self.assertEqual((await self.post("/search "+canonical,uid=80)).status,200)
            self.assertIn(code,self.session.sent[-1].text)
        self.assertEqual((await self.callback("catalog:active:0",uid=81)).status,200)
        self.assertIn(f"shopid:{shop_key('Pizza Mia')}",self.buttons())
        self.assertIn(f"shopid:{shop_key('Синема Парк и Формула Кино')}",self.buttons())

    async def test_focused_catalog_preserves_removed_history_without_search_stats_or_callback_leaks(self):
        removed = (("Яндекс Маркет", "REMOVED_MARKET"), ("Хофф", "REMOVED_HOME"),
                   ("Lamoda", "REMOVED_FASHION"), ("ЛЭТУАЛЬ", "REMOVED_BEAUTY"),
                   ("ЛитРес", "REMOVED_BOOK"), ("Яндекс Путешествия", "REMOVED_TRAVEL"),
                   ("Яндекс Музыка", "REMOVED_MUSIC"), ("Мир Кубиков", "REMOVED_KIDS"),
                   ("Вкусно — и точка", "REMOVED_MEAL"), ("Ситидрайв", "REMOVED_RIDE"),
                   ("ВкусВилл", "REMOVED_GROCERY"), ("VkusVill", "REMOVED_GROCERY_ALIAS"))
        for shop, code in removed:
            self.db.add(shop, code, "10%", "fixture", "", None)
        self.db.add("Ozon", "GENERAL", "10%", "fixture", "", None)
        self.db.add("Ебидоеби", "GENERAL_SUSHI", "10%", "fixture", "", None)
        self.db.add("Ситилинк", "ЗИМА", "10%", "fixture", "", None)
        self.assertEqual(len(STATIC_SHOPS), 35)
        self.assertEqual(len(CATEGORY_LABELS), 8)
        for section in CATEGORY_LABELS:
            self.assertTrue(ShopCatalog([]).names(section))
        self.assertEqual((await self.post("/stats")).status, 200)
        self.assertIn("Активных промокодов: 2", self.session.sent[-1].text)
        self.assertEqual((await self.post("/start", uid=90)).status,200)
        self.assertIn("35 магазинов",self.session.sent[-1].text)
        self.assertIn("из них с опубликованными активными промокодами — 2",self.session.sent[-1].text)
        for section in ("fashion", "beauty", "home", "books", "travel"):
            self.assertNotIn(f"catalog:{section}:0", self.buttons())
        self.assertEqual((await self.callback("catalog:active:0", uid=90)).status,200)
        self.assertIn(f"shopid:{shop_key('Ozon')}",self.buttons())
        self.assertIn(f"shopid:{shop_key('Ёбидоёби')}",self.buttons())
        self.assertNotIn(f"shopid:{shop_key('Ситилинк')}",self.buttons())
        for i,(shop,code) in enumerate(removed):
            uid=200+i
            self.assertEqual((await self.post("/search "+shop,uid=uid)).status,200)
            self.assertIn("Ничего не найдено",self.session.sent[-1].text)
            self.assertEqual((await self.post("/search "+code,uid=uid)).status,200)
            self.assertIn("Ничего не найдено",self.session.sent[-1].text)
            self.assertEqual((await self.callback("shop:"+shop,uid=uid)).status,200)
            self.assertIn("Магазин убран",self.session.sent[-1].text)
            self.assertEqual((await self.callback(f"shopid:{shop_key(shop)}",uid=uid)).status,200)
            self.assertIn("Магазин убран",self.session.sent[-1].text)
        for i,section in enumerate(("fashion","beauty","home","books","travel","auto")):
            self.assertEqual((await self.callback(f"catalog:{section}:0",uid=300+i)).status,200)
            self.assertIn("раздел убран",self.session.sent[-1].text)
        self.session.sent.clear()
        self.assertEqual((await self.post("/latest",uid=99)).status,200)
        out = " ".join(m.text for m in self.session.sent if isinstance(m, SendMessage))
        self.assertIn("GENERAL",out)
        self.assertIn("GENERAL_SUSHI",out)
        self.assertNotIn("REMOVED_",out)
        self.assertNotIn("ЗИМА",out)
        # Only public reads are filtered; all old rows stay intact.
        with self.db.connect() as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM trial_promos WHERE active=1").fetchone()[0], len(removed)+3)

    async def test_auto_category_removed_everywhere_without_deleting_history(self):
        for shop, code in (("Exist","AUTO1"),("Autodoc","AUTO2"),("Колеса Даром","AUTO3")):
            self.db.add(shop,code,"1%","matching fixture","",None)
        self.db.add("Ozon","PUBLIC","1%","matching fixture","",None)
        self.assertEqual(self.db.count(),4)
        self.assertEqual((await self.post("/start")).status,200)
        self.assertIn("35 магазинов",self.session.sent[-1].text)
        self.assertIn("из них с опубликованными активными промокодами — 1",self.session.sent[-1].text)
        self.assertNotIn("catalog:auto:0",self.buttons())
        self.assertEqual((await self.callback("catalog:active:0")).status,200)
        active_buttons=self.buttons()
        self.assertIn(f"shopid:{shop_key('Ozon')}",active_buttons)
        for shop in ("Exist","Экзист","Автодок","Autodoc","Колёса Даром","Колеса Даром"):
            self.assertNotIn(f"shopid:{shop_key(shop)}",active_buttons)
            self.assertEqual((await self.post("/shops "+shop)).status,200)
            self.assertIn("Магазин не найден",self.session.sent[-1].text)
            self.assertEqual((await self.callback("shop:"+shop)).status,200)
            self.assertIn("Магазин убран",self.session.sent[-1].text)
            self.assertEqual((await self.callback(f"shopid:{shop_key(shop)}")).status,200)
            self.assertIn("Магазин убран",self.session.sent[-1].text)
            self.assertEqual((await self.post(f"/add {shop} | NEW | 1% | Test | |")).status,200)
            self.assertIn("не входит в разрешённый список",self.session.sent[-1].text)
        for command in ("/latest","/search matching"):
            self.session.sent.clear()
            await self.post(command)
            text=" ".join(m.text for m in self.session.sent if isinstance(m,SendMessage))
            self.assertIn("PUBLIC",text)
            for code in ("AUTO1","AUTO2","AUTO3"):
                self.assertNotIn(code,text)
        self.assertEqual((await self.post("/stats")).status,200)
        self.assertIn("Активных промокодов: 1",self.session.sent[-1].text)
        self.assertEqual(self.db.count(),4)
        self.assertEqual((await self.post("/remove Autodoc | AUTO2")).status,200)
        self.assertIn("Код скрыт",self.session.sent[-1].text)
        self.assertEqual(self.db.count(),3)
        with self.db.connect() as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM trial_promos").fetchone()[0],4)

    async def test_owner_rejects_new_unlisted_but_can_remove_old_rows(self):
        self.db.add("Braun","OLD","1%","Fixture","",None)
        self.assertEqual((await self.post("/add Braun | NEW | 10% | Fixture | |")).status,200)
        self.assertIn("не входит в разрешённый список",self.session.sent[-1].text)
        self.assertEqual(self.db.count(),1)
        self.assertEqual((await self.post("/remove Braun | OLD")).status,200)
        self.assertIn("Код скрыт",self.session.sent[-1].text)
        self.assertEqual(self.db.count(),0)
        self.assertEqual((await self.post("/add ДНС | GOOD | 10% | Fixture | |")).status,200)
        self.assertEqual(self.db.count(),1)
        self.assertEqual((await self.post("/search DNS")).status,200)
        self.assertIn("GOOD",self.session.sent[-1].text)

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
