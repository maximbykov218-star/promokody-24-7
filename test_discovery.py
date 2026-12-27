"""Offline tests for authorized feed parsing and private candidate cache."""
import asyncio
import tempfile
import unittest
from datetime import datetime, timezone, timedelta
from pathlib import Path
from unittest.mock import patch, AsyncMock
from discovery import Discovery, FeedError, parse_csv, official_feed_url
from promo_db import PromoDB

HEADER = "id;advcampaign_name;species;promocode;description;date_start;date_end;discount;site;status\n"
GOOD = "1;Example Store;promocode;EXAMPLE123;test fixture;2026-01-01;2099-12-31;10%;https://example.com/promo?affiliate=1;active\n"
EXPIRED = "2;Example Store;promocode;OLD;test fixture;2025-01-01;2025-12-31;10%;https://example.com;active\n"
FUTURE = "3;Example Store;promocode;FUTURE;test fixture;2099-01-01;2099-12-31;10%;https://example.com;active\n"
NO_CODE = "4;Example Store;action;;test fixture;2026-01-01;2099-12-31;10%;https://example.com;active\n"
OFF = "5;Example Store;promocode;OFF;test fixture;2026-01-01;2099-12-31;10%;https://example.com;inactive\n"
UNDATED = "6;Example Store;promocode;NOEND;test fixture;2026-01-01;;10%;https://example.com;active\n"

class ParserTest(unittest.TestCase):
    def test_only_active_codes(self):
        raw=(HEADER+GOOD+EXPIRED+FUTURE+NO_CODE+OFF+UNDATED+GOOD).encode()
        x=parse_csv(raw,datetime(2026,12,27,19,tzinfo=timezone.utc))
        self.assertEqual(len(x),1)
        self.assertEqual(x[0][2],"EXAMPLE123")
        self.assertEqual(x[0][5],"https://example.com/promo")

    def test_schema_errors(self):
        with self.assertRaises(FeedError):
            parse_csv(b"<html>Login</html>")
        with self.assertRaises(FeedError):
            parse_csv(b"code,shop\nFAKE,example")
        self.assertEqual(parse_csv(HEADER.encode()),[])

    def test_only_official_hosts(self):
        self.assertTrue(official_feed_url("https://store.admitad.com/export/?secret=fixture"))
        self.assertFalse(official_feed_url("https://store.admitad.com.evil.example/export"))
        self.assertFalse(official_feed_url("http://store.admitad.com/export"))
        self.assertFalse(official_feed_url("https://store.admitad.com@evil.example/export"))

class DiscoveryTest(unittest.IsolatedAsyncioTestCase):
    async def test_complete_refresh_preserves_public_catalog_and_stale_cache(self):
        with tempfile.TemporaryDirectory() as t:
            db=PromoDB(db_path=str(Path(t)/"promo.db")); db.init(); db.init_discovery()
            db.add("Example","KEEP","20%","test", "", None)
            discovery=Discovery(db,"https://store.admitad.com/export/?secret=fixture")
            with patch("discovery.download_csv",new=AsyncMock(return_value=(HEADER+GOOD).encode())):
                result=await discovery.refresh(force=True)
            self.assertIn("кандидатов: 1",result)
            self.assertEqual(db.count(),1)
            rows=db.candidates()
            self.assertEqual(len(rows),1)
            self.assertEqual(rows[0]["code"],"EXAMPLE123")
            self.assertEqual(db.get()[0]["code"],"KEEP")
            self.assertIsNotNone(db.candidates_last_sync())
            discovery.last_attempt=0
            with patch("discovery.download_csv",new=AsyncMock(side_effect=FeedError("Ошибка"))):
                result=await discovery.refresh(force=True)
            self.assertEqual(result,"Ошибка")
            self.assertEqual(len(db.candidates()),1)
            self.assertEqual(db.count(),1)

    async def test_unconfigured_never_fetches(self):
        with tempfile.TemporaryDirectory() as t:
            db=PromoDB(db_path=str(Path(t)/"promo.db")); db.init(); db.init_discovery()
            d=Discovery(db)
            self.assertIn("нужен источник", await d.refresh())

if __name__=="__main__":
    unittest.main()
