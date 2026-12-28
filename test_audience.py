import concurrent.futures
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from aiohttp.test_utils import TestClient, TestServer
from aiogram import Bot
from test_trial import FakeTelegram, SECRET
from trial_bot import make_dispatcher, make_app
from promo_db import PromoDB
from audience import Audience, M, periods

class AudienceTests(unittest.TestCase):
    def test_duplicates_periods_concurrency_and_persistence(self):
        with tempfile.TemporaryDirectory() as d:
            db=PromoDB(db_path=str(Path(d)/'data.db'))
            a=Audience(db,b'test-key')
            a.init()
            with concurrent.futures.ThreadPoolExecutor(5) as pool:
                list(pool.map(lambda i:a.observe(i%100,'2026-12-28'),range(500)))
            a=Audience(db,b'test-key')
            _,values=a.report('2026-12-28')
            self.assertTrue(all(95<=n<=105 and actions==500 for n,actions in values))
            a.observe(777777777,'2026-12-29')
            self.assertEqual(a.report('2026-12-29')[1][0],(1,1))
            self.assertEqual(a.report('2026-12-29')[1][1][1],501)
            self.assertEqual(a.report('2027-01-01')[1][2],(0,0))
            with db.connect() as conn:
                rows=list(conn.execute('SELECT * FROM audience_aggregates'))
                self.assertEqual(set(rows[0].keys()),{'period_type','period_start','registers','interactions'})
                self.assertTrue(all(len(r['registers'])==M*2 for r in rows))
            a.observe(999,'2027-03-01')
            with db.connect() as conn:
                self.assertEqual(conn.execute('SELECT COUNT(*) FROM audience_aggregates').fetchone()[0],3)

class AudienceWebhookTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp=tempfile.TemporaryDirectory()
        self.db=PromoDB(db_path=str(Path(self.temp.name)/'data.db'))
        self.a=Audience(self.db,b'test-key')
        self.session=FakeTelegram()
        self.bot=Bot("123456789:TEST_TOKEN_NOT_REAL",session=self.session)
        self.dp=make_dispatcher(self.db,{42},audience=self.a)
        self.client=TestClient(TestServer(make_app(self.bot,self.dp,self.db,SECRET,audience=self.a)))
        await self.client.start_server()
        self.n=0

    async def asyncTearDown(self):
        await self.client.close()
        self.temp.cleanup()

    async def post(self, uid, text='/start',secret=SECRET,chat='private'):
        self.n+=1
        data={"update_id":self.n,"message":{"message_id":self.n,"date":1700000000,
              "from":{"id":uid,"is_bot":False,"first_name":"test"},"chat":{"id":uid,"type":chat},"text":text,
              "entities":[{"type":"bot_command","offset":0,"length":len(text.split()[0])}]}}
        return await self.client.post('/telegram',json=data,headers={'X-Telegram-Bot-Api-Secret-Token':secret})

    async def test_owner_stats_and_no_profiles(self):
        for uid in (42,43,43,77):
            self.assertEqual((await self.post(uid)).status,200)
        self.assertIn('без сохранения ID посетителей', self.session.sent[-1].text)
        self.assertEqual((await self.post(99,secret='bad')).status,401)
        self.assertEqual((await self.post(100,chat='group')).status,200)
        self.assertEqual((await self.post(42,'/stats')).status,200)
        self.assertIn('≈ 2 чел. / 3 обращений',self.session.sent[-1].text)
        self.assertEqual((await self.post(43,'/stats')).status,200)
        self.assertIn('только владельцу',self.session.sent[-1].text)
        with patch.object(self.a,'observe',side_effect=RuntimeError('test')):
            self.assertEqual((await self.post(78)).status,200)
            self.assertIn('Бесплатно',self.session.sent[-1].text)
